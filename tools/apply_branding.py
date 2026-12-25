#!/usr/bin/env python3
"""川岳远程 v5：基于 RustDesk 1.5.3 的品牌化 + 极致流畅度 + 拖拽传桌面 + 账号防掉线/记密码 + 免代理直连 + 一键更新 + 手机快捷栏。

用法:
  python3 apply_branding.py \
    --src <rustdesk 源码目录> \
    --icon <大图标PNG> \
    [--icon-small <小尺寸简化PNG>] \
    [--host remote.example.com] \
    [--api-server https://remote.example.com] \
    [--key <服务端公钥>] \
    [--preview-dir <预览输出目录>]

环境变量支持（当未传对应命令行参数时自动读取）:
  CHUANYUE_SERVER_HOST   ID/中继服务器域名或 IP（必填，建议通过 Secrets 传入）
  CHUANYUE_RELAY_SERVER  中继地址（默认留空，自动跟随 hbbs -r 下发）
  CHUANYUE_API_SERVER    自建 API 地址（默认 "https://<host>"；传 "NONE" 可关闭）
  CHUANYUE_LEGACY_HOSTS  可选，逗号分隔的历史域名/旧 IP 列表
  CHUANYUE_PUB_KEY       服务端 Ed25519 公钥内容

特点:
  1. 可重复执行（已改过的地方会跳过）；任何预期锚点找不到都会报错退出，防止官方升级后静默漏改。
  2. 流畅度优化写入 DEFAULT_SETTINGS / DEFAULT_DISPLAY_SETTINGS（非 OVERWRITE），
     同时源码级修复无硬编主机（如 GT 1030）Auto 回落慢速 AOM AV1 的问题。
  3. 远程桌面窗口原生支持拖拽文件/文件夹直传远程电脑桌面（Desktop）。
  4. 主界面显眼登录入口 + 记住用户名密码 + 401 静默自动重登 + 消除审计重试 40 秒风暴。
"""
import argparse
import base64
import io
import os
import re
import sys
from pathlib import Path


def _stdio_utf8():
    """Windows CI 默认 cp1252，中文 print/sys.exit 会触发 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_stdio_utf8()

# ---- 品牌常量 ----
APP_NAME = "ChuanyueRemote"          # 内部名：仅限 ASCII 字母数字（安装目录/服务名/IPC/URI 协议共用）
DISPLAY_NAME = "川岳远程"             # 界面显示名
DISPLAY_NAME_EN = "Chuanyue Remote"  # Windows RC 文件属性（1252 代码页，只放 ASCII）
ANDROID_APP_ID = "com.chuanyue.remote"

# 版本号自增基线：保留 Cargo.toml=1.5.3（维持协议与 MSI WiX 数字版本兼容），
# 对 flutter/pubspec.yaml 注入 1.5.3-v<build_num>+<71+build_num>，同步到内置更新器
CHUANYUE_BUILD = 24
UPSTREAM_BASE_VERSION = "1.5.3"
UPSTREAM_PUBSPEC_BUILD = 71

# 默认服务器配置（公开构建仓不内置真实域名，必须由参数或 Secrets 传入）
DEFAULT_HOST = ""

# 流畅度默认预设（面向 2~3 人办公场景，兼顾无硬编旧卡与未来升级 NVENC/QuickSync 硬编显卡）
# - enable-udp-punch=Y / enable-ipv6-punch=Y / enable-webrtc=Y（v13 全面开放 UDP/KCP + WebRTC ICE 并发打洞）
# - direct-server=N    : 默认关闭 21118 明文直连，全量走 RustDesk 原生绿盾端到端加密
# - image_quality      : balanced（平衡画质，清晰度够办公且显著降低码率与软编压力）
# - codec-preference   : auto（v4 已将回落链改为 HW H265 > HW H264 > SW VP8，无硬编走并行 VP8，有硬编自动吃满）
# - custom-fps         : 60（v22 解锁默认 60FPS，对齐 UU 远程流畅度）
DEFAULT_IMAGE_QUALITY = "balanced"
DEFAULT_CODEC_PREF = "auto"
DEFAULT_CUSTOM_FPS = "60"

changed = []


def rust_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def edit(path, pairs, src, single_match=False):
    """逐条做精确字符串替换；已替换过的跳过；找不到或非预期多处匹配就报错退出。"""
    p = src / path
    if not p.exists():
        sys.exit(f"[失败] 目标文件不存在: {path}")
    t = p.read_text(encoding="utf-8")
    o = t
    for old, new in pairs:
        if new in t and (old not in t or old in new):
            continue  # 已改过（兼容 new 包含 old 的增量追加场景）
        elif old in t:
            cnt = t.count(old)
            if single_match and cnt != 1:
                sys.exit(f"[失败] {path}: 锚点期望唯一匹配 1 次，实际匹配 {cnt} 次: {old[:120]!r}")
            t = t.replace(old, new, 1 if single_match else -1)
        else:
            sys.exit(f"[失败] {path}: 找不到 {old!r}（官方代码可能变了，需要人工核对）")
    if t != o:
        p.write_text(t, encoding="utf-8")
        changed.append(path)


def build_default_settings_block(host: str, relay: str, api_server: str, pub_key: str) -> str:
    entries = [
        ("custom-rendezvous-server", host),
        ("key", pub_key),
        ("direct-server", "N"),
        ("ice-servers", f"stun:{host}:3478,stun:stun.hitv.com:3478,stun:stun.chat.bilibili.com:3478,stun:stun.cloudflare.com:3478"),
    ]
    if relay:
        entries.insert(1, ("relay-server", relay))
    if api_server and api_server.upper() != "NONE":
        idx = 2 if relay else 1
        entries.insert(idx, ("api-server", api_server))
    lines = ["pub static ref DEFAULT_SETTINGS: RwLock<HashMap<String, String>> = RwLock::new(HashMap::from(["]
    for k, v in entries:
        lines.append(f'        ("{rust_escape(k)}".to_owned(), "{rust_escape(v)}".to_owned()),')
    lines.append("    ]));")
    return "\n".join(lines)


def build_default_local_settings_block() -> str:
    entries = [
        ("enable-udp-punch", "Y"),
        ("enable-ipv6-punch", "Y"),
        ("enable-tcp-punch", "Y"),
        ("enable-webrtc", "Y"),
    ]
    lines = ["pub static ref DEFAULT_LOCAL_SETTINGS: RwLock<HashMap<String, String>> = RwLock::new(HashMap::from(["]
    for k, v in entries:
        lines.append(f'        ("{rust_escape(k)}".to_owned(), "{rust_escape(v)}".to_owned()),')
    lines.append("    ]));")
    return "\n".join(lines)


def build_default_display_settings_block() -> str:
    entries = [
        ("image_quality", DEFAULT_IMAGE_QUALITY),
        ("codec-preference", DEFAULT_CODEC_PREF),
        ("custom-fps", DEFAULT_CUSTOM_FPS),
    ]
    lines = ["pub static ref DEFAULT_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = RwLock::new(HashMap::from(["]
    for k, v in entries:
        lines.append(f'        ("{rust_escape(k)}".to_owned(), "{rust_escape(v)}".to_owned()),')
    lines.append("    ]));")
    return "\n".join(lines)


def text_changes(src: Path, host: str, relay: str, api_server: str, pub_key: str, android_controller_only: bool = False):
    # 1) 内置服务器、API、公钥、内部名与流畅度默认预设
    default_settings_new = build_default_settings_block(host, relay, api_server, pub_key)
    default_local_new = build_default_local_settings_block()
    default_display_new = build_default_display_settings_block()

    edit("libs/hbb_common/src/config.rs", [
        ('pub const RENDEZVOUS_SERVERS: &[&str] = &["rs-ny.rustdesk.com"];',
         f'pub const RENDEZVOUS_SERVERS: &[&str] = &["{rust_escape(host)}"];'),
        ('pub const RS_PUB_KEY: &str = "OeVuKk5nlHiXp+APNn0Y3pC1Iwpwn44JGqrQCsWqmBw=";',
         f'pub const RS_PUB_KEY: &str = "{rust_escape(pub_key)}";'),
        ('pub static ref APP_NAME: RwLock<String> = RwLock::new("RustDesk".to_owned());',
         f'pub static ref APP_NAME: RwLock<String> = RwLock::new("{APP_NAME}".to_owned());'),
        ('pub static ref DEFAULT_SETTINGS: RwLock<HashMap<String, String>> = Default::default();',
         default_settings_new),
        ('pub static ref DEFAULT_LOCAL_SETTINGS: RwLock<HashMap<String, String>> = Default::default();',
         default_local_new),
        ('pub static ref DEFAULT_DISPLAY_SETTINGS: RwLock<HashMap<String, String>> = Default::default();',
         default_display_new),
    ], src)

    # 2) 翻译里的 "RustDesk" 显示成「川岳远程」（内部名保持 ASCII）
    edit("src/lang.rs", [
        ('                let app_name = crate::get_app_name();\n                if !app_name.contains("RustDesk") {',
         f'                let app_name = "{DISPLAY_NAME}".to_owned(); // chuanyue: display name\n                if !app_name.contains("RustDesk") {{'),
    ], src)

    # 3) Windows 可执行文件属性 / 包元数据
    edit("Cargo.toml", [
        ('description = "RustDesk Remote Desktop"\ndefault-run',
         f'description = "{DISPLAY_NAME_EN}"\ndefault-run'),
        ('ProductName = "RustDesk"', f'ProductName = "{DISPLAY_NAME_EN}"'),
        ('FileDescription = "RustDesk Remote Desktop"', f'FileDescription = "{DISPLAY_NAME_EN}"'),
        ('OriginalFilename = "rustdesk.exe"', f'OriginalFilename = "{APP_NAME}.exe"'),
        ('name = "RustDesk"\nidentifier = "com.carriez.rustdesk"',
         f'name = "{APP_NAME}"\nidentifier = "{ANDROID_APP_ID}"'),
    ], src)
    edit("flutter/windows/runner/Runner.rc", [
        ('VALUE "FileDescription", "RustDesk Remote Desktop" "\\0"',
         f'VALUE "FileDescription", "{DISPLAY_NAME_EN}" "\\0"'),
        ('VALUE "OriginalFilename", "rustdesk.exe" "\\0"',
         f'VALUE "OriginalFilename", "{APP_NAME}.exe" "\\0"'),
        ('VALUE "ProductName", "RustDesk" "\\0"',
         f'VALUE "ProductName", "{DISPLAY_NAME_EN}" "\\0"'),
    ], src)
    edit("flutter/windows/runner/main.cpp", [
        ('std::wstring app_name = L"RustDesk";', f'std::wstring app_name = L"{APP_NAME}";'),
    ], src)

    # 4) Android：应用名、包名（可与官方 RustDesk 共存）
    edit("flutter/android/app/src/main/res/values/strings.xml", [
        ('<string name="app_name">RustDesk</string>', f'<string name="app_name">{DISPLAY_NAME}</string>'),
        ("when RustDesk screen sharing", f"when {DISPLAY_NAME} screen sharing"),
        ("Keeps the RustDesk remote desktop", f"Keeps the {DISPLAY_NAME} remote desktop"),
    ], src)
    edit("flutter/android/app/build.gradle", [
        ('applicationId "com.carriez.flutter_hbb"', f'applicationId "{ANDROID_APP_ID}"'),
    ], src)
    if not android_controller_only:
        edit("flutter/android/app/src/main/AndroidManifest.xml", [
            ('android:label="RustDesk"', 'android:label="@string/app_name"'),
            ('android:label="RustDesk Input"', f'android:label="{DISPLAY_NAME} 输入"'),
        ], src)
        edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/MainService.kt", [
            ('const val DEFAULT_NOTIFY_TITLE = "RustDesk"', f'const val DEFAULT_NOTIFY_TITLE = "{DISPLAY_NAME}"'),
        ], src)
        edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/BootReceiver.kt", [
            ('"RustDesk is Open"', f'"{DISPLAY_NAME} 已启动"'),
        ], src)

    # 5) 手机首页标题
    edit("flutter/lib/mobile/pages/home_page.dart", [
        ("    return Text(bind.mainGetAppNameSync());\n  }\n}",
         f"    return Text('{DISPLAY_NAME}');\n  }}\n}}"),
    ], src)


def apply_android_controller_only(src: Path):
    """Android 纯控制端精简补丁：彻底移除手机被控专用权限/服务（无障碍/录屏/悬浮窗/开机自启），
    避免国产手机反诈/安全管家误报“远程操作高风险”拦截安装；保留完整控电脑功能。"""
    kt_dir = src / "flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb"

    # 1) 替换为干净的纯控制端 AndroidManifest.xml（并用 tools:node="remove" 防止插件反向合并高危权限）
    clean_manifest = """<?xml version="1.0" encoding="utf-8"?>
<manifest xmlns:android="http://schemas.android.com/apk/res/android"
    xmlns:tools="http://schemas.android.com/tools"
    package="com.carriez.flutter_hbb">

    <!-- 显式移除所有手机被控/反诈敏感权限，防止第三方依赖自动合并 -->
    <uses-permission android:name="android.permission.MANAGE_EXTERNAL_STORAGE" tools:node="remove" />
    <uses-permission android:name="android.permission.READ_EXTERNAL_STORAGE" tools:node="remove" />
    <uses-permission android:name="android.permission.WRITE_EXTERNAL_STORAGE" tools:node="remove" />
    <uses-permission android:name="android.permission.BIND_ACCESSIBILITY_SERVICE" tools:node="remove" />
    <uses-permission android:name="android.permission.SYSTEM_ALERT_WINDOW" tools:node="remove" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE" tools:node="remove" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_MEDIA_PROJECTION" tools:node="remove" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_MICROPHONE" tools:node="remove" />
    <uses-permission android:name="android.permission.FOREGROUND_SERVICE_SPECIAL_USE" tools:node="remove" />
    <uses-permission android:name="android.permission.RECEIVE_BOOT_COMPLETED" tools:node="remove" />
    <uses-permission android:name="android.permission.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS" tools:node="remove" />

    <uses-permission android:name="android.permission.RECORD_AUDIO" tools:node="remove" />
    <uses-permission android:name="android.permission.POST_NOTIFICATIONS" tools:node="remove" />

    <!-- 仅保留纯控制端所需零隐私基础网络权限 -->
    <uses-permission android:name="android.permission.INTERNET" />
    <uses-permission android:name="android.permission.ACCESS_NETWORK_STATE" />
    <uses-permission android:name="android.permission.WAKE_LOCK" />

    <queries>
        <intent>
            <action android:name="android.support.customtabs.action.CustomTabsService" />
        </intent>
    </queries>

    <application
        android:name=".MainApplication"
        android:icon="@mipmap/ic_launcher"
        android:label="@string/app_name"
        android:roundIcon="@mipmap/ic_launcher_round"
        android:supportsRtl="true">

        <activity
            android:name=".MainActivity"
            android:configChanges="orientation|keyboardHidden|keyboard|screenSize|smallestScreenSize|locale|layoutDirection|fontScale|screenLayout|density|uiMode|navigation"
            android:exported="true"
            android:hardwareAccelerated="true"
            android:launchMode="singleTop"
            android:theme="@style/LaunchTheme"
            android:windowSoftInputMode="adjustResize">
            <intent-filter>
                <action android:name="android.intent.action.MAIN" />
                <category android:name="android.intent.category.LAUNCHER" />
            </intent-filter>

            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <category android:name="android.intent.category.BROWSABLE" />
                <data android:scheme="chuanyueremote" />
            </intent-filter>
        </activity>

        <meta-data
            android:name="flutterEmbedding"
            android:value="2" />
    </application>

</manifest>
"""
    manifest_path = src / "flutter/android/app/src/main/AndroidManifest.xml"
    if (
        not manifest_path.exists()
        or (
            "android.intent.action.SEND" not in manifest_path.read_text(encoding="utf-8")
            and manifest_path.read_text(encoding="utf-8") != clean_manifest
        )
    ):
        manifest_path.write_text(clean_manifest, encoding="utf-8")
        changed.append("flutter/android/app/src/main/AndroidManifest.xml")

    # 2) 删除无障碍配置 XML 资源
    acc_xml = src / "flutter/android/app/src/main/res/xml/accessibility_service_config.xml"
    if acc_xml.exists():
        acc_xml.unlink()
        changed.append("flutter/android/app/src/main/res/xml/accessibility_service_config.xml(deleted)")

    # 3) 用极简桩类替换 5 个手机被控专用 Kotlin 组件，确保 DEX 层也无 AccessibilityService/MediaProjection/Overlay API
    stubs = {
        "InputService.kt": """package com.carriez.flutter_hbb

// 纯控制端精简桩
class InputService {
    fun disableSelf() {}

    companion object {
        var ctx: InputService? = null
        val isOpen: Boolean
            get() = false
    }
}
""",
        "MainService.kt": """package com.carriez.flutter_hbb

import android.app.Service
import android.content.Intent
import android.os.Binder
import android.os.IBinder

// 纯控制端精简桩
class MainService : Service() {
    inner class LocalBinder : Binder() {
        fun getService(): MainService = this@MainService
    }

    private val binder = LocalBinder()

    override fun onBind(intent: Intent?): IBinder = binder

    fun startCapture(): Boolean = false
    fun destroy() {}
    fun checkMediaPermission(): Boolean = false
    fun cancelNotification(id: Int) {}
    fun onVoiceCallStarted(): Boolean = false
    fun onVoiceCallClosed(): Boolean = false

    companion object {
        var isReady: Boolean = false
        var isStart: Boolean = false
    }
}
""",
        "FloatingWindowService.kt": """package com.carriez.flutter_hbb

import android.app.Service
import android.content.Intent
import android.os.IBinder

// 纯控制端精简桩：不含悬浮窗逻辑
class FloatingWindowService : Service() {
    override fun onBind(intent: Intent?): IBinder? = null
}
""",
        "BootReceiver.kt": """package com.carriez.flutter_hbb

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

// 纯控制端精简桩：不含开机自启广播
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context?, intent: Intent?) {}
}
""",
        "PermissionRequestTransparentActivity.kt": """package com.carriez.flutter_hbb

import android.app.Activity
import android.os.Bundle

// 纯控制端精简桩：不含录屏授权请求
class PermissionRequestTransparentActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setResult(RESULT_CANCELED)
        finish()
    }
}
""",
    }
    for fname, content in stubs.items():
        dst_kt = kt_dir / fname
        if not dst_kt.exists() or dst_kt.read_text(encoding="utf-8") != content:
            dst_kt.write_text(content, encoding="utf-8")
            changed.append(f"flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/{fname}")

    # 4) 清理 MainActivity.kt、common.kt、AudioRecordHandle.kt 中残留的被控端调用与 MediaProjection/无障碍引用
    edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/MainActivity.kt", [
        ("""    private fun requestMediaProjection() {
        val intent = Intent(this, PermissionRequestTransparentActivity::class.java).apply {
            action = ACT_REQUEST_MEDIA_PROJECTION
        }
        startActivityForResult(intent, REQ_INVOKE_PERMISSION_ACTIVITY_MEDIA_PROJECTION)
    }""",
         """    private fun requestMediaProjection() {
        Log.d(logTag, "controller-only build: screen sharing disabled")
    }"""),
        ("""    override fun onStart() {
        super.onStart()
        stopService(Intent(this, FloatingWindowService::class.java))
    }""",
         """    override fun onStart() {
        super.onStart()
    }"""),
    ], src)

    edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/common.kt", [
        ("""            // don't pass package name when launch ACTION_ACCESSIBILITY_SETTINGS
            if (ACTION_ACCESSIBILITY_SETTINGS != action) {
                data = Uri.parse("package:" + context.packageName)
            }""",
         """            data = Uri.parse("package:" + context.packageName)"""),
    ], src)

    edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/AudioRecordHandle.kt", [
        ("import android.media.projection.MediaProjection\n", ""),
        ("mediaProjection: MediaProjection?", "mediaProjection: Any?"),
        ("""        } else {
            mediaProjection?.let {
                var apcc = AudioPlaybackCaptureConfiguration.Builder(it)
                .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                .addMatchingUsage(AudioAttributes.USAGE_ALARM)
                .addMatchingUsage(AudioAttributes.USAGE_GAME)
                .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN).build();
                builder.setAudioPlaybackCaptureConfig(apcc);
            } ?: let {
                Log.d(logTag, "createAudioRecorder failed, mediaProjection null")
                return false
            }
        }""",
         """        } else {
            Log.d(logTag, "controller-only build: playback capture disabled")
            return false
        }"""),
    ], src)


def apply_v4_optimizations(src: Path):
    """川岳远程 v4 五大源码增强：
    1. 无硬编主机 Auto 强制优先 VP8（避免 GT 1030 掉进极慢 AOM AV1 软编）
    2. 兼容 lejianwen/rustdesk-api 审计返回体，消除 40s 重试风暴
    3. 远程桌面窗口原生拖拽文件/文件夹直传远程桌面（Desktop）
    4. 记住用户名密码 + 401 静默重登
    5. 桌面端与手机端主界面醒目登录入口
    """
    # 1) 编码器源码级根治：无硬编时 Auto 优先 VP8，有硬编依然走 H265/H264
    edit("libs/scrap/src/common/codec.rs", [
        ("""        // auto: h265 > h264 > av1/vp9/vp8
        let av1_test = Config::get_option(base::config::keys::OPTION_AV1_TEST) != "N";
        let mut auto_codec = if av1_useable && av1_test {
            CodecFormat::AV1
        } else {
            CodecFormat::VP9
        };
        if h264_useable {
            auto_codec = CodecFormat::H264;
        }
        if h265_useable {
            auto_codec = CodecFormat::H265;
        }
        if auto_codec == CodecFormat::VP9 || auto_codec == CodecFormat::AV1 {
            let mut system = System::new();
            system.refresh_memory();
            if vp8_useable && system.total_memory() <= 4 * 1024 * 1024 * 1024 {
                // 4 Gb
                auto_codec = CodecFormat::VP8
            }
        }""",
         """        // chuanyue v4: auto prefers HW H265 > HW H264 > SW VP8 (avoid slow CPU AOM AV1/VP9 on GT 1030)
        let av1_test = Config::get_option(base::config::keys::OPTION_AV1_TEST) != "N";
        let mut auto_codec = if vp8_useable {
            CodecFormat::VP8
        } else if av1_useable && av1_test {
            CodecFormat::AV1
        } else {
            CodecFormat::VP9
        };
        if h264_useable {
            auto_codec = CodecFormat::H264;
        }
        if h265_useable {
            auto_codec = CodecFormat::H265;
        }"""),
    ], src)

    # 2) 审计接口兼容 + 远程桌面会话直接允许接收文件
    edit("src/server/connection.rs", [
        ("""                            if text.trim().is_empty() {
                                return Ok(text);
                            }""",
         """                            let trimmed = text.trim();
                            if trimmed.is_empty()
                                || serde_json::from_str::<Value>(trimmed)
                                    .ok()
                                    .and_then(|v| v.get("code")?.as_i64())
                                    == Some(0)
                            {
                                return Ok(text);
                            }"""),
        ("                    let mut handle_fa = self.file_transfer.is_some();",
         "                    let mut handle_fa = self.file_transfer.is_some() || self.file;"),
    ], src)

    # 3) 被控端 CM 解析 __CHUANYUE_DESKTOP__/ 占位路径到当前桌面用户的真实 Desktop
    if "__CHUANYUE_RECEIVED__/" not in (src / "src/ui_cm_interface.rs").read_text(encoding="utf-8"):
        edit("src/ui_cm_interface.rs", [
            ("""#[cfg(not(any(target_os = "ios")))]
async fn handle_fs(""",
             """#[cfg(not(any(target_os = "ios")))]
fn resolve_chuanyue_desktop_path(path: String) -> String {
    const PREFIX_SLASH: &str = "__CHUANYUE_DESKTOP__/";
    const PREFIX_BACKSLASH: &str = "__CHUANYUE_DESKTOP__\\\\";
    let rel = if let Some(rest) = path.strip_prefix(PREFIX_SLASH) {
        rest
    } else if let Some(rest) = path.strip_prefix(PREFIX_BACKSLASH) {
        rest
    } else {
        return path;
    };
    let mut dst = hbb_common::directories_next::UserDirs::new()
        .and_then(|u| u.desktop_dir().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| {
            let home = std::env::var_os("USERPROFILE")
                .or_else(|| std::env::var_os("HOME"))
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("."));
            home.join("Desktop")
        });
    for part in rel.split(['/', '\\\\']) {
        if !part.is_empty() && part != "." && part != ".." {
            dst.push(part);
        }
    }
    dst.to_string_lossy().into_owned()
}

#[cfg(not(any(target_os = "ios")))]
async fn handle_fs("""),
        ("""        ipc::FS::CreateDir { path, id } => {
            create_dir(path, id, tx).await;
        }
        ipc::FS::NewWrite {
            path,
            id,
            file_num,
            mut files,
            overwrite_detection,
            total_size,
            conn_id,
        } => {""",
         """        ipc::FS::CreateDir { path, id } => {
            let path = resolve_chuanyue_desktop_path(path);
            create_dir(path, id, tx).await;
        }
        ipc::FS::NewWrite {
            path,
            id,
            file_num,
            mut files,
            overwrite_detection,
            total_size,
            conn_id,
        } => {
            let path = resolve_chuanyue_desktop_path(path);"""),
        ], src)

    # 4) Flutter model.dart: 截获 jobId >= 900000 的桌面拖拽传文件进度/结果/同名覆盖确认事件
    edit("flutter/lib/models/model.dart", [
        ("""      } else if (name == 'job_progress') {
        parent.target?.fileModel.jobController.tryUpdateJobProgress(evt);
      } else if (name == 'job_done') {
        bool? refresh =
            await parent.target?.fileModel.jobController.jobDone(evt);
        if (refresh == true) {
          // many job done for delete directory
          // todo: refresh may not work when confirm delete local directory
          parent.target?.fileModel.refreshAll();
        }
      } else if (name == 'job_error') {
        parent.target?.fileModel.handleJobError(evt);
      } else if (name == 'override_file_confirm') {
        parent.target?.fileModel.postOverrideFileConfirm(evt);""",
         """      } else if (name == 'job_progress') {
        final dropId = int.tryParse((evt['id'] ?? '').toString());
        if (dropId != null && dropId >= 900000) {
          parent.target?.onDropFileEvent?.call(name, evt);
        } else {
          parent.target?.fileModel.jobController.tryUpdateJobProgress(evt);
        }
      } else if (name == 'job_done') {
        final dropId = int.tryParse((evt['id'] ?? '').toString());
        if (dropId != null && dropId >= 900000) {
          parent.target?.onDropFileEvent?.call(name, evt);
        } else {
          bool? refresh =
              await parent.target?.fileModel.jobController.jobDone(evt);
          if (refresh == true) {
            // many job done for delete directory
            // todo: refresh may not work when confirm delete local directory
            parent.target?.fileModel.refreshAll();
          }
        }
      } else if (name == 'job_error') {
        final dropId = int.tryParse((evt['id'] ?? '').toString());
        if (dropId != null && dropId >= 900000) {
          parent.target?.onDropFileEvent?.call(name, evt);
        } else {
          parent.target?.fileModel.handleJobError(evt);
        }
      } else if (name == 'override_file_confirm') {
        final dropId = int.tryParse((evt['id'] ?? '').toString());
        if (dropId != null && dropId >= 900000) {
          final handler = parent.target?.onDropFileEvent;
          if (handler != null) {
            handler(name, evt);
          } else {
            await bind.sessionSetConfirmOverrideFile(
                sessionId: sessionId,
                actId: dropId,
                fileNum: int.tryParse((evt['file_num'] ?? '0').toString()) ?? 0,
                needOverride: false,
                remember: false,
                isUpload: evt['is_upload'] == 'true');
          }
        } else {
          parent.target?.fileModel.postOverrideFileConfirm(evt);
        }"""),
        ("""  final Map<int, TerminalModel> _terminalModels = {};""",
         """  void Function(String name, Map<String, dynamic> evt)? onDropFileEvent;

  // Terminal model registry for multiple terminals
  final Map<int, TerminalModel> _terminalModels = {};"""),
    ], src)

    # 5) Windows 多窗口补注册 DesktopDropPlugin（修复独立远程桌面窗口无法接收拖拽文件）
    edit("flutter/windows/runner/flutter_window.cpp", [
        ("#include <desktop_multi_window/desktop_multi_window_plugin.h>",
         "#include <desktop_multi_window/desktop_multi_window_plugin.h>\n#include <desktop_drop/desktop_drop_plugin.h>"),
        ("""    FlutterGpuTextureRendererPluginCApiRegisterWithRegistrar(
        registry->GetRegistrarForPlugin("FlutterGpuTextureRendererPluginCApi"));""",
         """    FlutterGpuTextureRendererPluginCApiRegisterWithRegistrar(
        registry->GetRegistrarForPlugin("FlutterGpuTextureRendererPluginCApi"));
    DesktopDropPluginRegisterWithRegistrar(
        registry->GetRegistrarForPlugin("DesktopDropPlugin"));"""),
    ], src)

    # 6) Desktop 远程画面支持直接拖放文件/文件夹发送到远程桌面（Desktop）
    edit("flutter/lib/desktop/pages/remote_page.dart", [
        ("import 'dart:async';\n",
         "import 'dart:async';\nimport 'dart:io';\n\nimport 'package:desktop_drop/desktop_drop.dart';\n"),
        ("  var _blockableOverlayState = BlockableOverlayState();",
         """  var _blockableOverlayState = BlockableOverlayState();
  final _isDraggingFiles = false.obs;
  final _isRetryingDirect = false.obs;
  final _dropStatusText = ''.obs;
  int _dropNextJobId = 900001;
  final Map<int, String> _dropJobNames = {};
  Timer? _dropHideTimer;

  Future<void> _handleRetryDirect() async {
    if (_isRetryingDirect.isTrue) return;
    _isRetryingDirect.value = true;
    try {
      final status = await bind.sessionPrepareRetryDirect(sessionId: sessionId);
      if (status == 'proxy') {
        showToast('当前代理设置限制直连，请检查「设置 -> 网络 -> 代理」');
        return;
      }
      if (status == 'ws') {
        showToast('当前使用 WebSocket 传输，直连受限');
        return;
      }
      if (status == 'connecting') {
        showToast('正在重连中，请稍候...');
        return;
      }
      if (status == 'not_found') {
        showToast('当前会话已关闭，请重新发起连接');
        return;
      }
      if (status == 'ok_cleared') {
        showToast('已解除该设备的强制中继锁定，正在重试直连...');
      }
      // 先将 waitForFirstImage 置 true，防止 imageReady 触发 dismissAll 秒关重连 Loading
      _ffi.ffiModel.waitForFirstImage.value = true;
      _ffi.ffiModel.reconnect(_ffi.dialogManager, sessionId, false);
      Future.delayed(const Duration(seconds: 15), () {
        if (mounted && _ffi.ffiModel.waitForFirstImage.isTrue) {
          showToast('直连重连耗时较长，可点击「取消」退出后重新进入');
        }
      });
    } catch (e) {
      showToast('重试直连失败：$e');
    } finally {
      Future.delayed(const Duration(milliseconds: 800), () {
        if (mounted) {
          _isRetryingDirect.value = false;
        }
      });
    }
  }"""),
        ("    _ffi.ffiModel.updateEventListener(sessionId, widget.id);",
         """    _ffi.ffiModel.updateEventListener(sessionId, widget.id);
    _ffi.onDropFileEvent = _handleDropFileEvent;"""),
        ("    _timer?.cancel();\n    _ffi.dialogManager.dismissAll();",
         """    _timer?.cancel();
    _dropHideTimer?.cancel();
    _ffi.onDropFileEvent = null;
    _ffi.dialogManager.dismissAll();"""),
        ("""    return Scaffold(
      backgroundColor: Theme.of(context).colorScheme.background,
      body: Obx(() {
        final imageReady = _ffi.ffiModel.pi.isSet.isTrue &&
            _ffi.ffiModel.waitForFirstImage.isFalse;
        if (imageReady) {
          // If the privacy mode(disable physical displays) is switched,
          // we should not dismiss the dialog immediately.
          if (DateTime.now().difference(togglePrivacyModeTime) >
              const Duration(milliseconds: 3000)) {
            // `dismissAll()` is to ensure that the state is clean.
            // It's ok to call dismissAll() here.
            _ffi.dialogManager.dismissAll();
            // Recreate the block state to refresh the state.
            _blockableOverlayState = BlockableOverlayState();
            _blockableOverlayState.applyFfi(_ffi);
          }
          // Block the whole `bodyWidget()` when dialog shows.
          return BlockableOverlay(
            underlying: bodyWidget(),
            state: _blockableOverlayState,
          );
        } else {
          // `_blockableOverlayState` is not recreated here.
          // The toolbar's block state won't work properly when reconnecting, but that's okay.
          return bodyWidget();
        }
      }),
    );""",
         """    return Scaffold(
      backgroundColor: Theme.of(context).colorScheme.background,
      body: DropTarget(
        onDragEntered: (_) => _isDraggingFiles.value = true,
        onDragExited: (_) => _isDraggingFiles.value = false,
        onDragDone: (details) {
          _isDraggingFiles.value = false;
          _handleDropDone(details);
        },
        child: Stack(
          children: [
            Obx(() {
              final imageReady = _ffi.ffiModel.pi.isSet.isTrue &&
                  _ffi.ffiModel.waitForFirstImage.isFalse;
              if (imageReady) {
                // If the privacy mode(disable physical displays) is switched,
                // we should not dismiss the dialog immediately.
                if (DateTime.now().difference(togglePrivacyModeTime) >
                    const Duration(milliseconds: 3000)) {
                  // `dismissAll()` is to ensure that the state is clean.
                  // It's ok to call dismissAll() here.
                  _ffi.dialogManager.dismissAll();
                  // Recreate the block state to refresh the state.
                  _blockableOverlayState = BlockableOverlayState();
                  _blockableOverlayState.applyFfi(_ffi);
                }
                // Block the whole `bodyWidget()` when dialog shows.
                return BlockableOverlay(
                  underlying: bodyWidget(),
                  state: _blockableOverlayState,
                );
              } else {
                // `_blockableOverlayState` is not recreated here.
                // The toolbar's block state won't work properly when reconnecting, but that's okay.
                return bodyWidget();
              }
            }),
            Obx(() => _isDraggingFiles.value
                ? IgnorePointer(
                    child: Container(
                      color: const Color(0x8800508F),
                      alignment: Alignment.center,
                      child: Container(
                        padding: const EdgeInsets.symmetric(
                            horizontal: 28, vertical: 18),
                        decoration: BoxDecoration(
                          color: Colors.black87,
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(
                              color: Colors.lightBlueAccent, width: 1.5),
                        ),
                        child: const Column(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            Icon(Icons.file_upload_outlined,
                                color: Colors.white, size: 42),
                            SizedBox(height: 10),
                            Text(
                              '松开鼠标，直接发送文件到远程电脑「桌面」',
                              style: TextStyle(
                                  color: Colors.white,
                                  fontSize: 16,
                                  fontWeight: FontWeight.w600),
                            ),
                          ],
                        ),
                      ),
                    ),
                  )
                : const SizedBox.shrink()),
            Obx(() {
              final msg = _dropStatusText.value;
              if (msg.isEmpty) return const SizedBox.shrink();
              return Positioned(
                right: 16,
                bottom: 16,
                child: IgnorePointer(
                  child: Material(
                    color: Colors.transparent,
                    child: Container(
                      constraints: const BoxConstraints(maxWidth: 360),
                      padding: const EdgeInsets.symmetric(
                          horizontal: 14, vertical: 10),
                      decoration: BoxDecoration(
                        color: const Color(0xDD1E242B),
                        borderRadius: BorderRadius.circular(8),
                        border: Border.all(
                            color: Colors.lightBlueAccent.withOpacity(0.5)),
                      ),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          const Icon(Icons.drive_folder_upload,
                              color: Colors.lightBlueAccent, size: 18),
                          const SizedBox(width: 8),
                          Flexible(
                            child: Text(
                              msg,
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              style: const TextStyle(
                                  color: Colors.white, fontSize: 13),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
              );
            }),
            Obx(() {
              if (_ffi.ffiModel.pi.isSet.isFalse ||
                  _ffi.ffiModel.waitForFirstImage.isTrue) {
                return const SizedBox.shrink();
              }
              final tag = ConnectionTypeState.tag(widget.id);
              if (!Get.isRegistered<ConnectionType>(tag: tag)) {
                return const SizedBox.shrink();
              }
              final ct = ConnectionTypeState.find(widget.id);
              if (ct.direct.value == kInvalidValueStr) {
                return const SizedBox.shrink();
              }
              final isDirect = ct.direct.value == ConnectionType.strDirect;
              final st = ct.stream_type.value;
              String label;
              if (isDirect) {
                if (st == 'EasyTier-P2P') {
                  label = '组网直连 · EasyTier P2P';
                } else if (st.startsWith('WebRTC')) {
                  label = 'P2P 直连 · $st';
                } else if (st == 'UDP' || st == 'IPv6') {
                  label = 'P2P 直连 · $st/KCP';
                } else {
                  label = '直连 · ${st.isEmpty ? 'TCP' : st}';
                }
              } else {
                label = '中继连接 (${st.isEmpty ? 'Relay' : st})';
              }
              return Positioned(
                top: 10,
                left: 12,
                child: Material(
                  color: Colors.transparent,
                  child: Container(
                    padding: const EdgeInsets.symmetric(
                        horizontal: 10, vertical: 5),
                    decoration: BoxDecoration(
                      color: const Color(0xCC0F172A),
                      borderRadius: BorderRadius.circular(999),
                      border: Border.all(
                        color: isDirect
                            ? const Color(0x8810B981)
                            : const Color(0x88EF4444),
                      ),
                    ),
                    child: Row(
                      mainAxisSize: MainAxisSize.min,
                      children: [
                        Container(
                          width: 8,
                          height: 8,
                          decoration: BoxDecoration(
                            color: isDirect
                                ? const Color(0xFF10B981)
                                : const Color(0xFFEF4444),
                            shape: BoxShape.circle,
                          ),
                        ),
                        const SizedBox(width: 6),
                        Text(
                          label,
                          style: const TextStyle(
                            color: Colors.white,
                            fontSize: 12,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                        if (!isDirect) ...[
                          const SizedBox(width: 8),
                          Obx(() {
                            final busy = _isRetryingDirect.isTrue;
                            return InkWell(
                              onTap: busy ? null : _handleRetryDirect,
                              borderRadius: BorderRadius.circular(999),
                              child: Container(
                                padding: const EdgeInsets.symmetric(
                                    horizontal: 8, vertical: 2),
                                decoration: BoxDecoration(
                                  color: busy
                                      ? const Color(0xFF475569)
                                      : const Color(0xFF2563EB),
                                  borderRadius: BorderRadius.circular(999),
                                ),
                                child: Text(
                                  busy ? '重连中...' : '重试直连',
                                  style: const TextStyle(
                                      color: Colors.white, fontSize: 11),
                                ),
                              ),
                            );
                          }),
                        ],
                      ],
                    ),
                  ),
                ),
              );
            }),
          ],
        ),
      ),
    );"""),
        ("""  @override
  bool get wantKeepAlive => true;
}

/// Tracks view size and DPR to update CanvasModel.updateViewStyle()""",
         """  @override
  bool get wantKeepAlive => true;

  void _handleDropDone(DropDoneDetails details) {
    if (_ffi.ffiModel.pi.isSet.isFalse || details.files.isEmpty) {
      return;
    }
    _dropHideTimer?.cancel();
    for (final file in details.files) {
      if (file.path.isEmpty) continue;
      final jobId = _dropNextJobId++;
      _dropJobNames[jobId] = file.name;
      bool isDir = false;
      try {
        isDir = FileSystemEntity.isDirectorySync(file.path);
      } catch (_) {}
      bind.sessionSendFiles(
        sessionId: sessionId,
        actId: jobId,
        path: file.path,
        to: '__CHUANYUE_DESKTOP__/${file.name}',
        fileNum: 0,
        includeHidden: false,
        isRemote: false,
        isDir: isDir,
      );
    }
    final firstName = details.files.first.name;
    _dropStatusText.value = details.files.length == 1
        ? '正在发送到远程桌面：$firstName'
        : '正在发送 $firstName 等 ${details.files.length} 项到远程桌面...';
  }

  void _handleDropFileEvent(String name, Map<String, dynamic> evt) {
    final jobId = int.tryParse((evt['id'] ?? '').toString());
    if (jobId == null) return;
    final fname = _dropJobNames[jobId] ?? '文件';
    if (name == 'job_progress') {
      final finished = double.tryParse((evt['finished_size'] ?? '0').toString()) ?? 0;
      final mb = (finished / (1024 * 1024)).toStringAsFixed(1);
      _dropStatusText.value = '正在发送到远程桌面：$fname（已传 ${mb} MB）';
    } else if (name == 'job_done') {
      _dropJobNames.remove(jobId);
      _dropStatusText.value = '已发送到远程桌面：$fname';
      _dropHideTimer?.cancel();
      _dropHideTimer = Timer(const Duration(seconds: 4), () {
        if (_dropJobNames.isEmpty) {
          _dropStatusText.value = '';
        }
      });
    } else if (name == 'job_error') {
      _dropJobNames.remove(jobId);
      final err = (evt['err'] ?? '').toString();
      final hint = err.contains('__CHUANYUE_DESKTOP__') ||
              err.contains('No such file') ||
              err.contains('系统找不到指定')
          ? '（请确认被控电脑也已升级到川岳远程 v7）'
          : '';
      _dropStatusText.value = '发送失败（$fname）：$err$hint';
      _dropHideTimer?.cancel();
      _dropHideTimer = Timer(const Duration(seconds: 5), () {
        if (_dropJobNames.isEmpty) {
          _dropStatusText.value = '';
        }
      });
    } else if (name == 'override_file_confirm') {
      final fileNum = int.tryParse((evt['file_num'] ?? '0').toString()) ?? 0;
      final isUpload = evt['is_upload'] == 'true';
      final rawPath = (evt['read_path'] ?? fname).toString();
      if (!mounted) {
        bind.sessionSetConfirmOverrideFile(
          sessionId: sessionId,
          actId: jobId,
          fileNum: fileNum,
          needOverride: false,
          remember: false,
          isUpload: isUpload,
        );
        return;
      }
      bool applyAll = false;
      showDialog<bool>(
        context: context,
        barrierDismissible: false,
        builder: (ctx) => StatefulBuilder(
          builder: (ctx, setInner) => AlertDialog(
            title: const Text('远程桌面同名文件确认'),
            content: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text('远程电脑桌面已存在同名文件：\\n$rawPath\\n是否覆盖原有文件？'),
                const SizedBox(height: 10),
                Row(
                  children: [
                    Checkbox(
                      value: applyAll,
                      onChanged: (v) => setInner(() => applyAll = v ?? false),
                    ),
                    Expanded(
                      child: GestureDetector(
                        onTap: () => setInner(() => applyAll = !applyAll),
                        child: const Text('本次拖拽其余同名文件执行相同操作',
                            style: TextStyle(fontSize: 13)),
                      ),
                    ),
                  ],
                ),
              ],
            ),
            actions: [
              TextButton(
                onPressed: () => Navigator.of(ctx).pop(false),
                child: const Text('跳过'),
              ),
              ElevatedButton(
                onPressed: () => Navigator.of(ctx).pop(true),
                child: const Text('确认覆盖'),
              ),
            ],
          ),
        ),
      ).then((confirm) {
        bind.sessionSetConfirmOverrideFile(
          sessionId: sessionId,
          actId: jobId,
          fileNum: fileNum,
          needOverride: confirm == true,
          remember: applyAll,
          isUpload: isUpload,
        );
      });
    }
  }
}

/// Tracks view size and DPR to update CanvasModel.updateViewStyle()"""),
    ], src)
    # Fix missing closing brace note: _RemotePageState originally ends just before `class CursorPaint`, wait!
    # Check if there is anything between build() and CursorPaint! We will verify in test_v4_branding.py!

    # 6) 记住用户名和密码（login.dart）
    edit("flutter/lib/common/widgets/login.dart", [
        ("""Future<bool?> _openLoginDialog() async {
  var username =
      TextEditingController(text: UserModel.getLocalUserInfo()?['name'] ?? '');
  var password = TextEditingController();""",
         """Future<bool?> _openLoginDialog() async {
  final savedUser = bind.mainGetLocalOption(key: 'cy_saved_user');
  final savedPassRaw = bind.mainGetLocalOption(key: 'cy_saved_pass');
  var savedPass = '';
  if (isWindows && savedPassRaw.startsWith('dpapi1:')) {
    try {
      savedPass = await bind.cyUnsealSecret(sealed: savedPassRaw);
    } catch (_) {}
  } else if (savedPassRaw.isNotEmpty && !savedPassRaw.startsWith('dpapi1:')) {
    try {
      savedPass = utf8.decode(base64Decode(savedPassRaw));
      if (isWindows && savedPass.isNotEmpty) {
        final migrated = await bind.cySealSecret(plain: savedPass);
        if (migrated.startsWith('dpapi1:') &&
            await bind.cyUnsealSecret(sealed: migrated) == savedPass) {
          await bind.mainSetLocalOption(key: 'cy_saved_pass', value: migrated);
        }
      }
    } catch (_) {}
  }
  final initUser = UserModel.getLocalUserInfo()?['name'] ?? '';
  final remOpt = bind.mainGetLocalOption(key: 'cy_remember_creds');
  var rememberCreds = remOpt == 'Y' || (remOpt.isEmpty && savedPassRaw.isNotEmpty);
  var username =
      TextEditingController(text: initUser.isNotEmpty ? initUser : savedUser);
  var password = TextEditingController(text: savedPass);"""),
        ("""        await handleLoginResponse(resp, true, close);""",
         """        if (resp.access_token != null && resp.access_token!.isNotEmpty) {
          if (rememberCreds) {
            await bind.mainSetLocalOption(key: 'cy_remember_creds', value: 'Y');
            await bind.mainSetLocalOption(
                key: 'cy_saved_user', value: username.text.trim());
            if (isWindows) {
              final sealedPass = await bind.cySealSecret(plain: password.text);
              if (sealedPass.startsWith('dpapi1:') &&
                  await bind.cyUnsealSecret(sealed: sealedPass) == password.text) {
                await bind.mainSetLocalOption(
                    key: 'cy_saved_pass', value: sealedPass);
              }
            } else {
              await bind.mainSetLocalOption(
                  key: 'cy_saved_pass',
                  value: base64Encode(utf8.encode(password.text)));
            }
          } else {
            await bind.mainSetLocalOption(key: 'cy_remember_creds', value: 'N');
            await bind.mainSetLocalOption(key: 'cy_saved_user', value: '');
            await bind.mainSetLocalOption(key: 'cy_saved_pass', value: '');
          }
        }
        await handleLoginResponse(resp, true, close);"""),
        ("""          LoginWidgetUserPass(
            username: username,
            pass: password,
            usernameMsg: usernameMsg,
            passMsg: passwordMsg,
            isInProgress: isInProgress,
            curOP: curOP,
            onLogin: onLogin,
            userFocusNode: userFocusNode,
          ),
          thirdAuthWidget(),""",
         """          LoginWidgetUserPass(
            username: username,
            pass: password,
            usernameMsg: usernameMsg,
            passMsg: passwordMsg,
            isInProgress: isInProgress,
            curOP: curOP,
            onLogin: onLogin,
            userFocusNode: userFocusNode,
          ),
          Row(
            children: [
              Checkbox(
                value: rememberCreds,
                onChanged: (v) {
                  setState(() => rememberCreds = v ?? true);
                },
              ),
              GestureDetector(
                onTap: () {
                  setState(() => rememberCreds = !rememberCreds);
                },
                child: const Text('记住用户名和密码（自动重登防掉线）'),
              ),
            ],
          ),
          thirdAuthWidget(),"""),
    ], src)

    # 7) 401 时静默自动重登，防止掉线踢出（user_model.dart）
    edit("flutter/lib/models/user_model.dart", [
        ("bool refreshingUser = false;",
         "bool refreshingUser = false;\nbool _silentReloginInFlight = false;"),
        ("""      if (status == 401 || status == 400) {
        reset(resetOther: status == 401);
        return;
      }""",
         """      if (status == 401 || status == 400) {
        final remOpt = bind.mainGetLocalOption(key: 'cy_remember_creds');
        final savedPassRaw = bind.mainGetLocalOption(key: 'cy_saved_pass');
        final canAutoRelogin =
            remOpt == 'Y' || (remOpt.isEmpty && savedPassRaw.isNotEmpty);
        if (status == 401 && !_silentReloginInFlight && canAutoRelogin) {
          final savedUser = bind.mainGetLocalOption(key: 'cy_saved_user').trim();
          var savedPass = '';
          if (isWindows && savedPassRaw.startsWith('dpapi1:')) {
            try {
              savedPass = await bind.cyUnsealSecret(sealed: savedPassRaw);
            } catch (_) {}
          } else if (savedPassRaw.isNotEmpty && !savedPassRaw.startsWith('dpapi1:')) {
            try {
              savedPass = utf8.decode(base64Decode(savedPassRaw));
              if (isWindows && savedPass.isNotEmpty) {
                final migrated = await bind.cySealSecret(plain: savedPass);
                if (migrated.startsWith('dpapi1:') &&
                    await bind.cyUnsealSecret(sealed: migrated) == savedPass) {
                  await bind.mainSetLocalOption(key: 'cy_saved_pass', value: migrated);
                }
              }
            } catch (_) {}
          }
          if (savedUser.isNotEmpty && savedPass.isNotEmpty) {
            _silentReloginInFlight = true;
            try {
              final reloginResp = await login(LoginRequest(
                  username: savedUser,
                  password: savedPass,
                  id: await bind.mainGetMyId(),
                  uuid: await bind.mainGetUuid(),
                  autoLogin: true,
                  type: HttpType.kAuthReqTypeAccount));
              if (reloginResp.access_token != null &&
                  reloginResp.access_token!.isNotEmpty) {
                await bind.mainSetLocalOption(
                    key: 'access_token', value: reloginResp.access_token!);
                await bind.mainSetLocalOption(
                    key: 'user_info', value: jsonEncode(reloginResp.user ?? {}));
                await updateOtherModels();
                return;
              }
            } catch (e) {
              debugPrint('Silent relogin failed: $e');
            } finally {
              _silentReloginInFlight = false;
            }
          }
        }
        reset(resetOther: status == 401);
        return;
      }"""),
    ], src)

    # 8) 桌面与手机端 UI 在 apply_v8_ui_overhaul 中统一构建（保留此处仅作 v4 账密与连接底座完成标记）


# ---------------- v5 优化 ----------------
def apply_v5_optimizations(src: Path, host: str, api_server: str, build_num: int = CHUANYUE_BUILD, legacy_hosts=None):
    """川岳远程 v5+ 增强：
    1. 请求 {host} 及历史域名/IP 强制绕过系统代理（彻底免疫代理冲突）
    2. 递增 flutter/pubspec.yaml 原生版本号并与内置一键自动更新保持同步
    3. 登录后默认直达「地址簿 / 我的设备」标签页
    4. Android 纯控端远程画面右侧竖栏（对标 UU 远程，零新增系统权限）
    """
    ver_label = f"{UPSTREAM_BASE_VERSION}-v{build_num}"
    pubspec_ver = f"{ver_label}+{UPSTREAM_PUBSPEC_BUILD + build_num}"

    # 0) 递增 Flutter/Android/Windows 原生版本号（pubspec.yaml）
    edit("flutter/pubspec.yaml", [
        (f"version: {UPSTREAM_BASE_VERSION}+{UPSTREAM_PUBSPEC_BUILD}",
         f"version: {pubspec_ver}"),
    ], src)
    api_base = (api_server or "").strip().rstrip("/")
    if not api_base or api_base.upper() == "NONE":
        manifest_url = f"https://{host}/releases/latest.json"
    else:
        manifest_url = f"{api_base}/releases/latest.json"

    # 1) 源码级绕过系统代理（flutter/lib/utils/http_service.dart）
    _direct_hosts = []
    for _dh in [host] + list(legacy_hosts or []):
        _dh = _dh.strip()
        if _dh and _dh not in _direct_hosts:
            _direct_hosts.append(_dh)
    _direct_expr = " || ".join(f"url.host == '{_dh}'" for _dh in _direct_hosts)
    edit("flutter/lib/utils/http_service.dart", [
        ("""    // Use Rust HTTP implementation for non-web platforms for consistency.
    var useFlutterHttp = (isWeb || kIsWeb);
    if (!useFlutterHttp) {
      final enableFlutterHttpOnRust =
          mainGetLocalBoolOptionSync(kOptionEnableFlutterHttpOnRust);
      // Use flutter http if:
      // Not `enableFlutterHttpOnRust` and no proxy is set
      useFlutterHttp =
          !(enableFlutterHttpOnRust || await bind.mainGetProxyStatus());
    }""",
         f"""    // Use Rust HTTP implementation for non-web platforms for consistency.
    var useFlutterHttp = (isWeb || kIsWeb);
    final isChuanyueDirectHost =
        {_direct_expr};
    if (!useFlutterHttp && !isChuanyueDirectHost) {{
      final enableFlutterHttpOnRust =
          mainGetLocalBoolOptionSync(kOptionEnableFlutterHttpOnRust);
      // Use flutter http if:
      // Not `enableFlutterHttpOnRust` and no proxy is set
      useFlutterHttp =
          !(enableFlutterHttpOnRust || await bind.mainGetProxyStatus());
    }}"""),
    ], src)

    # 2) 生成 chuanyue_updater.dart（v23 加固：HTTPS 强校验 + Range 断点续传 + 总长/PE头/SHA256 完整性核验 + runInShell:false + 跳过此版）
    updater_code = f"""import 'dart:convert';
import 'dart:io';

import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/models/platform_model.dart';
import 'package:flutter_hbb/utils/http_service.dart' as cy_http;
import 'package:url_launcher/url_launcher.dart';

const int kChuanyueBuild = {build_num};
const String kChuanyueVersionLabel = '{ver_label}';
const String kChuanyueUpdateManifestUrl = '{manifest_url}';

bool _cyUpdateCheckRunning = false;
bool _cySilentCheckedOnce = false;

Future<void> checkChuanyueUpdate(BuildContext context,
    {{bool silent = true}}) async {{
  if (_cyUpdateCheckRunning) return;
  if (silent && _cySilentCheckedOnce) return;
  _cyUpdateCheckRunning = true;
  if (silent) {{
    _cySilentCheckedOnce = true;
  }}
  try {{
    final resp = await cy_http.HttpService().sendRequest(
      Uri.parse(kChuanyueUpdateManifestUrl),
      cy_http.HttpMethod.get,
    );
    if (resp.statusCode != 200) {{
      if (!silent) {{
        showToast('检查更新失败（HTTP ${{resp.statusCode}}）');
      }}
      return;
    }}
    final data = jsonDecode(utf8.decode(resp.bodyBytes));
    if (data is! Map<String, dynamic>) return;
    final isWin = !kIsWeb && Platform.isWindows;
    final platformBuildKey = isWin ? 'windows_build' : 'android_build';
    final remoteBuild =
        int.tryParse('${{data[platformBuildKey] ?? data['build'] ?? 0}}') ?? 0;
    final remoteVersion = (data['version'] ?? '').toString().trim();
    final notes = (data['notes'] ?? '').toString().trim();
    final winUrl = (data['windows_exe_url'] ?? '').toString().trim();
    final apkUrl = (data['android_apk_url'] ?? '').toString().trim();
    final expectedSha256 = (isWin
            ? (data['windows_sha256'] ?? data['sha256'] ?? '')
            : (data['android_sha256'] ?? ''))
        .toString()
        .trim()
        .toLowerCase();

    if (remoteBuild <= kChuanyueBuild) {{
      if (!silent) {{
        showToast('当前已是最新版本（$kChuanyueVersionLabel）');
      }}
      return;
    }}

    if (silent) {{
      final skippedBuild = int.tryParse(
              bind.mainGetLocalOption(key: 'cy_skipped_update_build')) ??
          0;
      if (remoteBuild <= skippedBuild) {{
        return;
      }}
    }}

    if (!context.mounted) return;
    final downloadUrl = isWin ? winUrl : apkUrl;
    if (downloadUrl.isEmpty) return;

    await showDialog<void>(
      context: context,
      barrierDismissible: true,
      builder: (ctx) => _ChuanyueUpdateDialog(
        remoteBuild: remoteBuild,
        version: remoteVersion.isNotEmpty ? remoteVersion : 'v$remoteBuild',
        notes: notes,
        downloadUrl: downloadUrl,
        expectedSha256: expectedSha256,
      ),
    );
  }} catch (e) {{
    if (!silent) {{
      showToast('检查更新出错：$e');
    }}
  }} finally {{
    _cyUpdateCheckRunning = false;
  }}
}}

class _ChuanyueUpdateDialog extends StatefulWidget {{
  final int remoteBuild;
  final String version;
  final String notes;
  final String downloadUrl;
  final String expectedSha256;

  const _ChuanyueUpdateDialog({{
    required this.remoteBuild,
    required this.version,
    required this.notes,
    required this.downloadUrl,
    required this.expectedSha256,
  }});

  @override
  State<_ChuanyueUpdateDialog> createState() => _ChuanyueUpdateDialogState();
}}

class _ChuanyueUpdateDialogState extends State<_ChuanyueUpdateDialog> {{
  bool _downloading = false;
  double _progress = 0;
  String _status = '';

  Future<void> _skipThisVersion() async {{
    await bind.mainSetLocalOption(
      key: 'cy_skipped_update_build',
      value: '${{widget.remoteBuild}}',
    );
    if (mounted) {{
      Navigator.of(context).pop();
      showToast('已跳过 ${{widget.version}}，有更高版本时再提醒您');
    }}
  }}

  Future<void> _startUpdate() async {{
    final uri = Uri.tryParse(widget.downloadUrl);
    if (uri == null || uri.scheme.toLowerCase() != 'https') {{
      setState(() => _status = '安全保护：更新链接必须使用 HTTPS 加密协议');
      return;
    }}

    if (!kIsWeb && Platform.isAndroid) {{
      await launchUrl(uri, mode: LaunchMode.externalApplication);
      if (mounted) Navigator.of(context).pop();
      return;
    }}

    if (!kIsWeb && Platform.isWindows) {{
      if (!RegExp(r'^[a-f0-9]{{64}}$').hasMatch(widget.expectedSha256)) {{
        setState(() => _status = '更新清单缺少有效的 SHA-256 校验值，已拒绝自动安装');
        return;
      }}
      setState(() {{
        _downloading = true;
        _status = '正在直连下载新版安装包（支持断流自动续传）...';
      }});
      final client = HttpClient()
        ..findProxy = ((_) => 'DIRECT')
        ..idleTimeout = const Duration(seconds: 60)
        ..connectionTimeout = const Duration(seconds: 20);
      try {{
        final baseLocal = Platform.environment['LOCALAPPDATA'];
        final updDir = (baseLocal != null && baseLocal.isNotEmpty)
            ? Directory('$baseLocal/ChuanyueRemote/updates')
            : await Directory.systemTemp.createTemp('cy_upd_');
        if (!await updDir.exists()) {{
          await updDir.create(recursive: true);
        }}
        final safeVer =
            widget.version.replaceAll(RegExp(r'[^a-zA-Z0-9._-]'), '_');
        final partFile =
            File('${{updDir.path}}/ChuanyueRemote-update-$safeVer.exe.part');
        final finalFile =
            File('${{updDir.path}}/ChuanyueRemote-update-$safeVer.exe');

        int existingBytes =
            await partFile.exists() ? await partFile.length() : 0;
        final req = await client.getUrl(uri);
        if (existingBytes > 0) {{
          req.headers.set(HttpHeaders.rangeHeader, 'bytes=$existingBytes-');
        }}
        final resp = await req.close();
        if (resp.statusCode == 416 && await partFile.exists()) {{
          await partFile.delete();
          throw const HttpException('本地缓存分片已过期，请再次点击重新下载');
        }}
        if (resp.statusCode != 200 && resp.statusCode != 206) {{
          throw HttpException('HTTP ${{resp.statusCode}}');
        }}

        final contentRange =
            (resp.headers.value(HttpHeaders.contentRangeHeader) ?? '').trim();
        final isResume = resp.statusCode == 206 &&
            contentRange.startsWith('bytes $existingBytes-');
        if (!isResume) {{
          existingBytes = 0;
        }}
        final contentLen = resp.contentLength;
        final total = contentLen > 0 ? existingBytes + contentLen : -1;
        if (total > 0 && total < 5 * 1024 * 1024) {{
          throw const FileSystemException('服务端返回安装包体积异常，已中止执行');
        }}
        if (total > 200 * 1024 * 1024) {{
          throw const FileSystemException('服务端返回安装包体积超过安全上限，已中止执行');
        }}

        final sink = partFile.openWrite(
            mode: isResume ? FileMode.append : FileMode.write);
        int received = existingBytes;
        try {{
          await for (final chunk in resp.timeout(const Duration(seconds: 45))) {{
            sink.add(chunk);
            received += chunk.length;
            if (received > 200 * 1024 * 1024) {{
              throw const FileSystemException('下载字节数超过安全上限，已中止');
            }}
            if (mounted) {{
              setState(() {{
                _progress =
                    total > 0 ? (received / total).clamp(0.0, 1.0).toDouble() : 0.0;
                final mb = (received / (1024 * 1024)).toStringAsFixed(1);
                _status = total > 0
                    ? '正在下载：$mb MB (${{(_progress * 100).toStringAsFixed(0)}}%)'
                    : '正在下载：$mb MB';
              }});
            }}
          }}
          await sink.flush();
        }} finally {{
          await sink.close();
        }}

        if (total <= 0 || received != total) {{
          throw FileSystemException(
              '下载流未完整结束（已缓存 ${{(received / 1024 / 1024).toStringAsFixed(1)}} MB，再次点击可断点续传）');
        }}

        // 核验 Windows PE 可执行文件头（'MZ' = 0x4D, 0x5A），拦截网关错误页伪装
        final raf = await partFile.open(mode: FileMode.read);
        List<int> magic;
        try {{
          magic = await raf.read(2);
        }} finally {{
          await raf.close();
        }}
        if (magic.length < 2 || magic[0] != 0x4D || magic[1] != 0x5A) {{
          await partFile.delete();
          throw const FileSystemException('下载文件不是有效的 Windows 安装程序，已清理');
        }}

        if (mounted) {{
          setState(() => _status = '正在校验安装包 SHA-256 完整性...');
        }}
        final actualHash =
            (await bind.cySha256File(path: partFile.path)).trim().toLowerCase();
        if (actualHash.length != 64 || actualHash != widget.expectedSha256) {{
          await partFile.delete();
          throw const FileSystemException('安装包 SHA-256 校验未通过，已拒绝运行并清理');
        }}

        if (await finalFile.exists()) {{
          await finalFile.delete();
        }}
        await partFile.rename(finalFile.path);

        if (!mounted) return;
        setState(() => _status = '完整性校验通过，正在启动安装程序...');
        await Process.start(
          finalFile.path,
          const [],
          mode: ProcessStartMode.detached,
          runInShell: false,
        );
        if (mounted) {{
          Navigator.of(context).pop();
          showToast('已启动新版安装程序，请按提示完成覆盖升级');
        }}
      }} catch (e) {{
        if (mounted) {{
          setState(() {{
            _downloading = false;
            _status = '更新未完成：$e';
          }});
        }}
      }} finally {{
        client.close(force: true);
      }}
      return;
    }}

    await launchUrl(uri, mode: LaunchMode.externalApplication);
    if (mounted) Navigator.of(context).pop();
  }}

  @override
  Widget build(BuildContext context) {{
    return AlertDialog(
      title: Text('发现川岳远程新版本：${{widget.version}}'),
      content: SizedBox(
        width: 390,
        child: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text('当前版本：$kChuanyueVersionLabel',
                style: const TextStyle(fontSize: 12, color: Colors.grey)),
            const SizedBox(height: 8),
            if (widget.notes.isNotEmpty)
              Text(widget.notes, style: const TextStyle(fontSize: 13.5)),
            if (_downloading || _status.isNotEmpty) ...[
              const SizedBox(height: 14),
              if (_downloading)
                LinearProgressIndicator(value: _progress > 0 ? _progress : null),
              const SizedBox(height: 6),
              Text(_status, style: const TextStyle(fontSize: 12)),
            ],
          ],
        ),
      ),
      actions: [
        TextButton(
          onPressed: _downloading ? null : _skipThisVersion,
          child: const Text('跳过这版·暂不提醒'),
        ),
        TextButton(
          onPressed: _downloading ? null : () => Navigator.of(context).pop(),
          child: const Text('稍后'),
        ),
        ElevatedButton.icon(
          onPressed: _downloading ? null : _startUpdate,
          icon: const Icon(Icons.download, size: 16),
          label: const Text('立即一键更新'),
        ),
      ],
    );
  }}
}}
"""
    updater_path = src / "flutter/lib/common/widgets/chuanyue_updater.dart"
    updater_path.parent.mkdir(parents=True, exist_ok=True)
    if not updater_path.exists() or updater_path.read_text(encoding="utf-8") != updater_code:
        updater_path.write_text(updater_code, encoding="utf-8")
        changed.append("flutter/lib/common/widgets/chuanyue_updater.dart")

    # 3) 登录后默认直达「地址簿 / 我的设备」标签页
    edit("flutter/lib/models/peer_tab_model.dart", [
        ("""    // init currentTab
    _currentTab =
        int.tryParse(bind.getLocalFlutterOption(k: kOptionPeerTabIndex)) ?? 0;""",
         """    // init currentTab
    final savedTabOpt = bind.getLocalFlutterOption(k: kOptionPeerTabIndex);
    final hasToken = bind.mainGetLocalOption(key: 'access_token').isNotEmpty;
    if (savedTabOpt.isEmpty &&
        hasToken &&
        PeerTabIndex.ab.index < isVisibleEnabled.length &&
        isVisibleEnabled[PeerTabIndex.ab.index]) {
      _currentTab = PeerTabIndex.ab.index;
    } else {
      _currentTab = int.tryParse(savedTabOpt) ?? 0;
    }"""),
    ], src)


# ---------------- v8 前端全面升级（对标 UU 远程双端 + 手机旋转与比例修复） ----------------
def apply_v8_ui_overhaul(src: Path, android_controller_only: bool = False):
    # 1) 全局主题美化（清爽浅灰蓝面板 + 统一现代蓝强调色）
    edit("flutter/lib/common.dart", [
        ("""  static const Color grayBg = Color(0xFFEFEFF2);
  static const Color accent = Color(0xFF0071FF);
  static const Color accent50 = Color(0x770071FF);
  static const Color accent80 = Color(0xAA0071FF);
  static const Color canvasColor = Color(0xFF212121);
  static const Color border = Color(0xFFCCCCCC);""",
         """  static const Color grayBg = Color(0xFFF4F6FA);
  static const Color accent = Color(0xFF2563EB);
  static const Color accent50 = Color(0x772563EB);
  static const Color accent80 = Color(0xAA2563EB);
  static const Color canvasColor = Color(0xFF101319);
  static const Color border = Color(0xFFE2E8F0);"""),
        ("""  static const Color button = Color(0xFF2C8CFF);""",
         """  static const Color button = Color(0xFF2563EB);"""),
    ], src)

    # 2) 生成桌面端 UU 风格双栏工作台（独立模块化文件，幂等写入）
    desktop_ws = r"""import 'dart:async';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/common/widgets/autocomplete.dart';
import 'package:flutter_hbb/common/widgets/chuanyue_updater.dart';
import 'package:flutter_hbb/common/widgets/login.dart';
import 'package:flutter_hbb/consts.dart';
import 'package:flutter_hbb/desktop/pages/connection_page.dart';
import 'package:flutter_hbb/desktop/pages/desktop_tab_page.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/peer_model.dart';
import 'package:flutter_hbb/models/platform_model.dart';
import 'package:flutter_hbb/models/server_model.dart';
import 'package:get/get.dart';
import 'package:provider/provider.dart';

class ChuanyueDesktopWorkspace extends StatefulWidget {
  const ChuanyueDesktopWorkspace({Key? key}) : super(key: key);

  @override
  State<ChuanyueDesktopWorkspace> createState() =>
      _ChuanyueDesktopWorkspaceState();
}

class _ChuanyueDesktopWorkspaceState extends State<ChuanyueDesktopWorkspace> {
  final AllPeersLoader _peersLoader = AllPeersLoader();
  final TextEditingController _assistIdController = TextEditingController();
  Timer? _onlinePollTimer;

  String _navMode = 'device'; // 'device' | 'all' | 'assist'
  String _selectedPeerId = '';
  bool _myDevicesExpanded = true;
  bool _assistExpanded = true;
  final Map<String, String> _aliasOverrides = {};

  @override
  void initState() {
    super.initState();
    _peersLoader.init(setState);
    _peersLoader.getAllPeers();
    _onlinePollTimer = Timer.periodic(const Duration(seconds: 8), (_) {
      if (!mounted) return;
      final ids = _collectPeers()
          .map((e) => e.id)
          .where((id) => id.isNotEmpty)
          .take(30)
          .toList();
      if (ids.isNotEmpty) {
        bind.queryOnlines(ids: ids);
      }
    });
  }

  @override
  void dispose() {
    _onlinePollTimer?.cancel();
    _peersLoader.clear();
    _assistIdController.dispose();
    super.dispose();
  }

  List<Peer> _collectPeers() {
    final map = <String, Peer>{};
    void addAll(Iterable<Peer> items) {
      for (final p in items) {
        if (p.id.isEmpty) continue;
        final cur = map[p.id];
        if (cur == null) {
          map[p.id] = Peer.copy(p);
        } else {
          final merged = Peer.copy(p.online && !cur.online ? p : cur);
          merged.online = cur.online || p.online;
          if (cur.alias.trim().isNotEmpty) {
            merged.alias = cur.alias;
          } else if (p.alias.trim().isNotEmpty) {
            merged.alias = p.alias;
          }
          map[p.id] = merged;
        }
      }
    }

    addAll(gFFI.abModel.allPeers());
    addAll(_peersLoader.peers);
    final list = map.values.toList();
    list.sort((a, b) {
      if (a.online != b.online) return a.online ? -1 : 1;
      return _displayPeerName(a).compareTo(_displayPeerName(b));
    });
    return list;
  }

  String _displayPeerName(Peer p) {
    if (_aliasOverrides.containsKey(p.id)) {
      final ov = (_aliasOverrides[p.id] ?? '').trim();
      if (ov.isNotEmpty) return ov;
      if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
      if (p.username.trim().isNotEmpty) return p.username.trim();
      return p.id;
    }
    if (p.alias.trim().isNotEmpty) return p.alias.trim();
    if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
    if (p.username.trim().isNotEmpty) return p.username.trim();
    return p.id;
  }

  Future<void> _showRenamePeerDialog(BuildContext context, Peer peer) async {
    var oldName = '';
    if (_aliasOverrides.containsKey(peer.id)) {
      oldName = (_aliasOverrides[peer.id] ?? '').trim();
    } else if (peer.alias.trim().isNotEmpty) {
      oldName = peer.alias.trim();
    } else {
      try {
        oldName = (await bind.mainGetPeerOption(id: peer.id, key: 'alias')).trim();
      } catch (_) {}
    }
    if (!mounted) return;
    final ctrl = TextEditingController(text: oldName);
    ctrl.selection = TextSelection(baseOffset: 0, extentOffset: oldName.length);

    final confirmed = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('修改设备备注'),
        content: SizedBox(
          width: 340,
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                '设备 ID：${peer.id}' +
                    (peer.hostname.trim().isNotEmpty ? '（${peer.hostname.trim()}）' : ''),
                style: const TextStyle(fontSize: 12.5, color: Color(0xFF64748B)),
              ),
              const SizedBox(height: 12),
              TextField(
                controller: ctrl,
                autofocus: true,
                decoration: const InputDecoration(
                  hintText: '输入备注名称（留空恢复默认主机名）',
                  border: OutlineInputBorder(),
                  isDense: true,
                ),
                onSubmitted: (v) => Navigator.of(ctx).pop(v.trim()),
              ),
            ],
          ),
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(null),
            child: const Text('取消'),
          ),
          ElevatedButton(
            onPressed: () => Navigator.of(ctx).pop(ctrl.text.trim()),
            child: const Text('保存'),
          ),
        ],
      ),
    );
    if (confirmed == null) return;
    final newName = confirmed.trim();
    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    try {
      if (gFFI.abModel.idContainByCurrent(peer.id)) {
        await gFFI.abModel.changeAlias(id: peer.id, alias: newName);
      } else {
        for (final ab in gFFI.abModel.addressbooks.values) {
          if (ab.canWrite() && ab.peers.any((e) => e.id == peer.id)) {
            await ab.changeAlias(id: peer.id, alias: newName);
            ab.peers.refresh();
          }
        }
      }
    } catch (_) {}
    try {
      await bind.mainSetPeerAlias(id: peer.id, alias: newName);
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}
    _peersLoader.getAllPeers();
    showToast(newName.isEmpty ? '已恢复默认设备名' : '已将备注修改为：$newName');
  }

  IconData _platformIcon(Peer p) {
    final plat = p.platform.toLowerCase();
    if (plat.contains('android') || plat.contains('ios')) {
      return Icons.smartphone_rounded;
    }
    if (plat.contains('mac')) return Icons.laptop_mac_rounded;
    if (plat.contains('linux')) return Icons.dns_rounded;
    return Icons.desktop_windows_rounded;
  }

  @override
  Widget build(BuildContext context) {
    final isOutgoingOnly = bind.isOutgoingOnly();
    return ChangeNotifierProvider.value(
      value: gFFI.serverModel,
      child: Obx(() {
        // Trigger rebuild when address book, alias or logged-in user changes
        final _ = gFFI.abModel.currentAbPeers.toList();
        final __ = gFFI.abModel.addressbooks.length;
        final uname = gFFI.userModel.userName.value.trim();
        final peers = _collectPeers();

        Peer? activePeer;
        if (peers.isNotEmpty) {
          activePeer = peers.firstWhere(
            (p) => p.id == _selectedPeerId,
            orElse: () => peers.first,
          );
        }

        return Container(
          color: const Color(0xFFFFFFFF),
          child: Row(
            children: [
              _buildSidebar(context, uname, peers, activePeer, isOutgoingOnly),
              Container(width: 1, color: const Color(0xFFE5EAF2)),
              Expanded(
                child: Column(
                  children: [
                    Expanded(
                      child: IndexedStack(
                        index: _navMode == 'all'
                            ? 1
                            : (_navMode == 'assist' || activePeer == null)
                                ? 2
                                : 0,
                        children: [
                          activePeer != null
                              ? _buildPeerHeroStage(
                                  context, activePeer, isOutgoingOnly)
                              : const SizedBox.shrink(),
                          Container(
                            color: Colors.white,
                            child: ConnectionPage(),
                          ),
                          _buildAssistStage(context, uname, isOutgoingOnly),
                        ],
                      ),
                    ),
                    if (!isOutgoingOnly) ...[
                      Container(height: 1, color: const Color(0xFFEFF3F8)),
                      Container(
                        color: const Color(0xFFFAFCFF),
                        child: OnlineStatusWidget(),
                      ),
                    ],
                  ],
                ),
              ),
            ],
          ),
        );
      }),
    );
  }

  Widget _buildSidebar(BuildContext context, String uname, List<Peer> peers,
      Peer? activePeer, bool isOutgoingOnly) {
    final isLogged = uname.isNotEmpty;
    return Container(
      width: 242,
      color: const Color(0xFFF4F6FA),
      child: Column(
        children: [
          // Top account card
          Container(
            padding: const EdgeInsets.fromLTRB(14, 14, 14, 10),
            child: Row(
              children: [
                Expanded(
                  child: isLogged
                      ? InkWell(
                          onTap: () => loginDialog(),
                          borderRadius: BorderRadius.circular(10),
                          child: Container(
                            padding: const EdgeInsets.symmetric(
                                horizontal: 10, vertical: 8),
                            decoration: BoxDecoration(
                              color: Colors.white,
                              borderRadius: BorderRadius.circular(10),
                              border:
                                  Border.all(color: const Color(0xFFE2E8F0)),
                            ),
                            child: Row(
                              children: [
                                Container(
                                  width: 8,
                                  height: 8,
                                  decoration: const BoxDecoration(
                                    color: Color(0xFF10B981),
                                    shape: BoxShape.circle,
                                  ),
                                ),
                                const SizedBox(width: 8),
                                Expanded(
                                  child: Text(
                                    uname,
                                    overflow: TextOverflow.ellipsis,
                                    style: const TextStyle(
                                      fontSize: 13,
                                      fontWeight: FontWeight.w600,
                                      color: Color(0xFF1E293B),
                                    ),
                                  ),
                                ),
                                Text(
                                  kChuanyueVersionLabel,
                                  style: const TextStyle(
                                    fontSize: 10.5,
                                    color: Color(0xFF64748B),
                                  ),
                                ),
                                const SizedBox(width: 6),
                                InkWell(
                                  onTap: () => gFFI.userModel.logOut(),
                                  child: const Tooltip(
                                    message: '退出登录',
                                    child: Icon(Icons.logout_rounded,
                                        size: 15, color: Color(0xFF94A3B8)),
                                  ),
                                ),
                              ],
                            ),
                          ),
                        )
                      : ElevatedButton.icon(
                          icon: const Icon(Icons.login_rounded, size: 16),
                          label: Text('登录川岳账号 ($kChuanyueVersionLabel)',
                              style: const TextStyle(fontSize: 12.5)),
                          style: ElevatedButton.styleFrom(
                            backgroundColor: const Color(0xFF2563EB),
                            foregroundColor: Colors.white,
                            elevation: 0,
                            padding: const EdgeInsets.symmetric(
                                vertical: 10, horizontal: 12),
                            shape: RoundedRectangleBorder(
                                borderRadius: BorderRadius.circular(10)),
                          ),
                          onPressed: () => loginDialog(),
                        ),
                ),
              ],
            ),
          ),
          // Scrollable nav tree
          Expanded(
            child: ListView(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 2),
              children: [
                _sectionHeader(
                  icon: Icons.devices_rounded,
                  title: '我的设备',
                  expanded: _myDevicesExpanded,
                  onTap: () =>
                      setState(() => _myDevicesExpanded = !_myDevicesExpanded),
                ),
                if (_myDevicesExpanded) ...[
                  if (peers.isEmpty)
                    Padding(
                      padding: const EdgeInsets.fromLTRB(12, 4, 12, 8),
                      child: Text(
                        isLogged ? '暂无已绑定设备，可点「全部设备」连接' : '登录后自动同步我的设备',
                        style: const TextStyle(
                            fontSize: 12, color: Color(0xFF94A3B8)),
                      ),
                    )
                  else
                    for (final peer in peers.take(12))
                      _buildSidebarPeerTile(
                        peer,
                        selected: _navMode == 'device' &&
                            activePeer?.id == peer.id,
                      ),
                  _buildSidebarNavTile(
                    icon: Icons.grid_view_rounded,
                    iconBg: const Color(0xFFE0ECFF),
                    iconColor: const Color(0xFF2563EB),
                    label: '全部设备 (${peers.length})',
                    selected: _navMode == 'all',
                    onTap: () => setState(() => _navMode = 'all'),
                  ),
                ],
                const SizedBox(height: 10),
                _sectionHeader(
                  icon: Icons.support_agent_rounded,
                  title: '远程协助',
                  expanded: _assistExpanded,
                  onTap: () =>
                      setState(() => _assistExpanded = !_assistExpanded),
                ),
                if (_assistExpanded) ...[
                  _buildSidebarNavTile(
                    icon: Icons.cast_connected_rounded,
                    iconBg: const Color(0xFFE0ECFF),
                    iconColor: const Color(0xFF2563EB),
                    label: '开始协助 / 连接 ID',
                    selected: _navMode == 'assist' ||
                        (_navMode == 'device' && activePeer == null),
                    onTap: () => setState(() => _navMode = 'assist'),
                  ),
                ],
              ],
            ),
          ),
          // Bottom utility strip
          Container(
            padding: const EdgeInsets.fromLTRB(10, 8, 10, 10),
            decoration: const BoxDecoration(
              border: Border(top: BorderSide(color: Color(0xFFE5EAF2))),
            ),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              children: [
                if (Platform.isWindows)
                  Row(
                    children: [
                      Expanded(
                        child: TextButton.icon(
                          style: TextButton.styleFrom(
                            foregroundColor: const Color(0xFF475569),
                            padding: const EdgeInsets.symmetric(
                                horizontal: 8, vertical: 6),
                            alignment: Alignment.centerLeft,
                          ),
                          icon: const Icon(Icons.system_update_alt, size: 15),
                          label: const Text('检查更新',
                              style: TextStyle(fontSize: 12)),
                          onPressed: () =>
                              checkChuanyueUpdate(context, silent: false),
                        ),
                      ),
                      Expanded(
                        child: TextButton.icon(
                          style: TextButton.styleFrom(
                            foregroundColor: const Color(0xFF475569),
                            padding: const EdgeInsets.symmetric(
                                horizontal: 8, vertical: 6),
                            alignment: Alignment.centerLeft,
                          ),
                          icon: const Icon(Icons.folder_open_rounded, size: 15),
                          label: const Text('打开桌面',
                              style: TextStyle(fontSize: 12)),
                          onPressed: () {
                            final home = Platform.environment['USERPROFILE'];
                            if (home != null && home.isNotEmpty) {
                              Process.start('explorer.exe', ['$home\\Desktop']);
                            }
                          },
                        ),
                      ),
                    ],
                  ),
                SizedBox(
                  width: double.infinity,
                  child: InkWell(
                    borderRadius: BorderRadius.circular(8),
                    onTap: DesktopTabPage.onAddSetting,
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                      child: Row(
                        children: [
                          Icon(Icons.settings_outlined,
                              size: 18, color: Color(0xFF475569)),
                          SizedBox(width: 8),
                          Text('设置',
                              style: TextStyle(
                                  fontSize: 13.5,
                                  color: Color(0xFF334155),
                                  fontWeight: FontWeight.w500)),
                        ],
                      ),
                    ),
                  ),
                ),
              ],
            ),
          ),
        ],
      ),
    );
  }

  Widget _sectionHeader({
    required IconData icon,
    required String title,
    required bool expanded,
    required VoidCallback onTap,
  }) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(8),
      child: Padding(
        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 8),
        child: Row(
          children: [
            Icon(icon, size: 16, color: const Color(0xFF64748B)),
            const SizedBox(width: 7),
            Expanded(
              child: Text(
                title,
                style: const TextStyle(
                  fontSize: 13,
                  fontWeight: FontWeight.w600,
                  color: Color(0xFF475569),
                ),
              ),
            ),
            Icon(
              expanded ? Icons.keyboard_arrow_up : Icons.keyboard_arrow_down,
              size: 17,
              color: const Color(0xFF94A3B8),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildSidebarPeerTile(Peer peer, {required bool selected}) {
    return GestureDetector(
      onSecondaryTapDown: (details) async {
        final pos = details.globalPosition;
        final action = await showMenu<String>(
          context: context,
          position: RelativeRect.fromLTRB(pos.dx, pos.dy, pos.dx, pos.dy),
          items: const [
            PopupMenuItem(value: 'connect', child: Text('进入桌面')),
            PopupMenuItem(value: 'rename', child: Text('修改备注名称')),
            PopupMenuItem(value: 'copy', child: Text('复制设备 ID')),
          ],
        );
        if (!mounted || action == null) return;
        if (action == 'connect') {
          connect(context, peer.id);
        } else if (action == 'rename') {
          await _showRenamePeerDialog(context, peer);
        } else if (action == 'copy') {
          Clipboard.setData(ClipboardData(text: peer.id));
          showToast('已复制设备 ID：${peer.id}');
        }
      },
      child: InkWell(
        onTap: () => setState(() {
          _selectedPeerId = peer.id;
          _navMode = 'device';
        }),
        borderRadius: BorderRadius.circular(8),
        child: Container(
          margin: const EdgeInsets.symmetric(vertical: 2),
          padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 8),
          decoration: BoxDecoration(
            color: selected ? const Color(0xFFE6ECF7) : Colors.transparent,
            borderRadius: BorderRadius.circular(8),
          ),
          child: Row(
            children: [
              Container(
                width: 3,
                height: 18,
                decoration: BoxDecoration(
                  color: selected ? const Color(0xFF2563EB) : Colors.transparent,
                  borderRadius: BorderRadius.circular(2),
                ),
              ),
              const SizedBox(width: 6),
              Container(
                width: 8,
                height: 8,
                decoration: BoxDecoration(
                  color: peer.online
                      ? const Color(0xFF10B981)
                      : const Color(0xFFCBD5E1),
                  shape: BoxShape.circle,
                ),
              ),
              const SizedBox(width: 8),
              Container(
                width: 24,
                height: 24,
                decoration: BoxDecoration(
                  color: peer.online
                      ? const Color(0xFF2563EB)
                      : const Color(0xFF94A3B8),
                  borderRadius: BorderRadius.circular(6),
                ),
                child: Icon(_platformIcon(peer), size: 15, color: Colors.white),
              ),
              const SizedBox(width: 9),
              Expanded(
                child: Text(
                  _displayPeerName(peer),
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: 13.5,
                    fontWeight: selected ? FontWeight.w600 : FontWeight.w500,
                    color: peer.online
                        ? const Color(0xFF0F172A)
                        : const Color(0xFF64748B),
                  ),
                ),
              ),
              if (selected)
                Tooltip(
                  message: '修改备注',
                  child: InkWell(
                    onTap: () => _showRenamePeerDialog(context, peer),
                    borderRadius: BorderRadius.circular(4),
                    child: const Padding(
                      padding: EdgeInsets.all(2),
                      child: Icon(Icons.edit_outlined,
                          size: 14, color: Color(0xFF64748B)),
                    ),
                  ),
                ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildSidebarNavTile({
    required IconData icon,
    required Color iconBg,
    required Color iconColor,
    required String label,
    required bool selected,
    required VoidCallback onTap,
  }) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(8),
      child: Container(
        margin: const EdgeInsets.symmetric(vertical: 2),
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 8),
        decoration: BoxDecoration(
          color: selected ? const Color(0xFFE6ECF7) : Colors.transparent,
          borderRadius: BorderRadius.circular(8),
        ),
        child: Row(
          children: [
            Container(
              width: 24,
              height: 24,
              decoration: BoxDecoration(
                color: iconBg,
                borderRadius: BorderRadius.circular(6),
              ),
              child: Icon(icon, size: 15, color: iconColor),
            ),
            const SizedBox(width: 10),
            Expanded(
              child: Text(
                label,
                overflow: TextOverflow.ellipsis,
                style: TextStyle(
                  fontSize: 13.5,
                  fontWeight: selected ? FontWeight.w600 : FontWeight.w500,
                  color: const Color(0xFF1E293B),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildPeerHeroStage(
      BuildContext context, Peer peer, bool isOutgoingOnly) {
    final name = _displayPeerName(peer);
    return SingleChildScrollView(
      padding: const EdgeInsets.fromLTRB(32, 26, 32, 24),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          // Header: status pill + big device title + ID
          Row(
            children: [
              Container(
                padding:
                    const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                decoration: BoxDecoration(
                  color: peer.online
                      ? const Color(0xFF0F172A)
                      : const Color(0xFFF1F5F9),
                  borderRadius: BorderRadius.circular(999),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Container(
                      width: 7,
                      height: 7,
                      decoration: BoxDecoration(
                        color: peer.online
                            ? const Color(0xFF22C55E)
                            : const Color(0xFF94A3B8),
                        shape: BoxShape.circle,
                      ),
                    ),
                    const SizedBox(width: 6),
                    Text(
                      peer.online ? '在线' : '离线',
                      style: TextStyle(
                        fontSize: 12,
                        fontWeight: FontWeight.w600,
                        color: peer.online
                            ? Colors.white
                            : const Color(0xFF64748B),
                      ),
                    ),
                  ],
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Row(
                  children: [
                    Flexible(
                      child: InkWell(
                        onTap: () => _showRenamePeerDialog(context, peer),
                        borderRadius: BorderRadius.circular(6),
                        child: Padding(
                          padding: const EdgeInsets.symmetric(
                              horizontal: 4, vertical: 2),
                          child: Text(
                            name,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              fontSize: 22,
                              fontWeight: FontWeight.w700,
                              color: Color(0xFF0F172A),
                            ),
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 4),
                    Tooltip(
                      message: '修改备注名称',
                      child: InkWell(
                        onTap: () => _showRenamePeerDialog(context, peer),
                        borderRadius: BorderRadius.circular(6),
                        child: const Padding(
                          padding: EdgeInsets.all(6),
                          child: Icon(Icons.edit_outlined,
                              size: 18, color: Color(0xFF64748B)),
                        ),
                      ),
                    ),
                  ],
                ),
              ),
              Container(
                padding:
                    const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
                decoration: BoxDecoration(
                  color: const Color(0xFFF8FAFC),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: const Color(0xFFE2E8F0)),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Text(
                      'ID: ${peer.id}',
                      style: const TextStyle(
                          fontSize: 12.5,
                          color: Color(0xFF475569),
                          fontWeight: FontWeight.w500),
                    ),
                    const SizedBox(width: 6),
                    InkWell(
                      onTap: () {
                        Clipboard.setData(ClipboardData(text: peer.id));
                        showToast('已复制设备 ID：${peer.id}');
                      },
                      child: const Icon(Icons.copy_rounded,
                          size: 14, color: Color(0xFF64748B)),
                    ),
                  ],
                ),
              ),
            ],
          ),
          const SizedBox(height: 18),
          // Hero Card + integrated bottom action bar (matching UU 远程 screenshot 1)
          Container(
            decoration: BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.circular(14),
              border: Border.all(color: const Color(0xFFE2E8F0)),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x0D0F172A),
                  blurRadius: 18,
                  offset: Offset(0, 6),
                ),
              ],
            ),
            clipBehavior: Clip.antiAlias,
            child: Column(
              children: [
                Material(
                  color: Colors.transparent,
                  child: InkWell(
                    onTap: () => connect(context, peer.id),
                    child: Container(
                      height: 240,
                      width: double.infinity,
                      decoration: const BoxDecoration(
                        gradient: LinearGradient(
                          begin: Alignment.topLeft,
                          end: Alignment.bottomRight,
                          colors: [
                            Color(0xFF7DD3FC),
                            Color(0xFF2563EB),
                            Color(0xFF1D4ED8),
                            Color(0xFF0F172A),
                          ],
                          stops: [0.0, 0.38, 0.72, 1.0],
                        ),
                      ),
                      child: Stack(
                        children: [
                          Positioned(
                            right: -40,
                            top: -50,
                            child: Container(
                              width: 240,
                              height: 240,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                gradient: RadialGradient(
                                  colors: [
                                    const Color(0xFF60A5FA).withOpacity(0.55),
                                    Colors.transparent,
                                  ],
                                ),
                              ),
                            ),
                          ),
                          Positioned(
                            left: -30,
                            bottom: -60,
                            child: Container(
                              width: 220,
                              height: 220,
                              decoration: BoxDecoration(
                                shape: BoxShape.circle,
                                gradient: RadialGradient(
                                  colors: [
                                    const Color(0xFF38BDF8).withOpacity(0.45),
                                    Colors.transparent,
                                  ],
                                ),
                              ),
                            ),
                          ),
                          Center(
                            child: Container(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 26, vertical: 12),
                              decoration: BoxDecoration(
                                color: Colors.black.withOpacity(0.28),
                                borderRadius: BorderRadius.circular(999),
                                border: Border.all(
                                    color: Colors.white.withOpacity(0.35)),
                              ),
                              child: const Row(
                                mainAxisSize: MainAxisSize.min,
                                children: [
                                  Text(
                                    '进入桌面',
                                    style: TextStyle(
                                      color: Colors.white,
                                      fontSize: 17,
                                      fontWeight: FontWeight.w600,
                                      letterSpacing: 0.5,
                                    ),
                                  ),
                                  SizedBox(width: 8),
                                  Icon(Icons.arrow_forward_rounded,
                                      color: Colors.white, size: 20),
                                ],
                              ),
                            ),
                          ),
                          Positioned(
                            left: 16,
                            bottom: 12,
                            child: Container(
                              padding: const EdgeInsets.symmetric(
                                  horizontal: 10, vertical: 4),
                              decoration: BoxDecoration(
                                color: Colors.black.withOpacity(0.28),
                                borderRadius: BorderRadius.circular(6),
                              ),
                              child: const Text(
                                '支持直接拖拽文件到远程桌面',
                                style: TextStyle(
                                    color: Colors.white70, fontSize: 11.5),
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ),
                // Attached action toolbar
                Container(
                  height: 52,
                  color: Colors.white,
                  child: Row(
                    children: [
                      Expanded(
                        child: _heroBarButton(
                          icon: Icons.folder_copy_outlined,
                          label: '文件传输',
                          onTap: () =>
                              connect(context, peer.id, isFileTransfer: true),
                        ),
                      ),
                      Container(
                          width: 1, height: 22, color: const Color(0xFFE5EAF2)),
                      Expanded(
                        child: _heroBarButton(
                          icon: Icons.terminal_rounded,
                          label: '终端',
                          onTap: () =>
                              connect(context, peer.id, isTerminal: true),
                        ),
                      ),
                      Container(
                          width: 1, height: 22, color: const Color(0xFFE5EAF2)),
                      Expanded(
                        child: _heroBarButton(
                          icon: Icons.apps_rounded,
                          label: '全部设备',
                          onTap: () => setState(() => _navMode = 'all'),
                        ),
                      ),
                    ],
                  ),
                ),
              ],
            ),
          ),
          if (!isOutgoingOnly) ...[
            const SizedBox(height: 22),
            const Text(
              '本机受控信息',
              style: TextStyle(
                fontSize: 14,
                fontWeight: FontWeight.w600,
                color: Color(0xFF475569),
              ),
            ),
            const SizedBox(height: 10),
            _buildLocalDeviceCard(context),
          ],
        ],
      ),
    );
  }

  Widget _heroBarButton({
    required IconData icon,
    required String label,
    required VoidCallback onTap,
  }) {
    return InkWell(
      onTap: onTap,
      child: SizedBox.expand(
        child: Row(
          mainAxisAlignment: MainAxisAlignment.center,
          children: [
            Icon(icon, size: 17, color: const Color(0xFF334155)),
            const SizedBox(width: 6),
            Text(
              label,
              style: const TextStyle(
                fontSize: 13,
                fontWeight: FontWeight.w500,
                color: Color(0xFF1E293B),
              ),
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildLocalDeviceCard(BuildContext context) {
    return Consumer<ServerModel>(
      builder: (context, model, _) {
        final showOneTime = model.approveMode != 'click' &&
            model.verificationMethod != kUsePermanentPassword;
        final idText = model.serverId.text.trim();
        final pwdText =
            showOneTime ? model.serverPasswd.text.trim() : '已启用固定密码验证';
        return Container(
          padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 16),
          decoration: BoxDecoration(
            color: const Color(0xFFF8FAFC),
            borderRadius: BorderRadius.circular(12),
            border: Border.all(color: const Color(0xFFE2E8F0)),
          ),
          child: Row(
            children: [
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text('本机识别码 (ID)',
                        style:
                            TextStyle(fontSize: 12, color: Color(0xFF64748B))),
                    const SizedBox(height: 4),
                    Row(
                      children: [
                        SelectableText(
                          idText.isNotEmpty ? idText : '--',
                          style: const TextStyle(
                            fontSize: 20,
                            fontWeight: FontWeight.w700,
                            color: Color(0xFF0F172A),
                          ),
                        ),
                        const SizedBox(width: 8),
                        IconButton(
                          padding: EdgeInsets.zero,
                          constraints: const BoxConstraints(),
                          icon: const Icon(Icons.copy_rounded,
                              size: 16, color: Color(0xFF64748B)),
                          tooltip: '复制本机 ID',
                          onPressed: () {
                            if (idText.isNotEmpty) {
                              Clipboard.setData(ClipboardData(text: idText));
                              showToast('已复制本机 ID：$idText');
                            }
                          },
                        ),
                      ],
                    ),
                  ],
                ),
              ),
              Container(width: 1, height: 40, color: const Color(0xFFE2E8F0)),
              const SizedBox(width: 20),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text('临时访问密码',
                        style:
                            TextStyle(fontSize: 12, color: Color(0xFF64748B))),
                    const SizedBox(height: 4),
                    Row(
                      children: [
                        Expanded(
                          child: SelectableText(
                            pwdText.isNotEmpty ? pwdText : '******',
                            style: const TextStyle(
                              fontSize: 16,
                              fontWeight: FontWeight.w600,
                              color: Color(0xFF1E293B),
                            ),
                          ),
                        ),
                        if (showOneTime)
                          IconButton(
                            padding: EdgeInsets.zero,
                            constraints: const BoxConstraints(),
                            icon: const Icon(Icons.refresh_rounded,
                                size: 17, color: Color(0xFF64748B)),
                            tooltip: '刷新临时密码',
                            onPressed: () =>
                                bind.mainUpdateTemporaryPassword(),
                          ),
                      ],
                    ),
                  ],
                ),
              ),
            ],
          ),
        );
      },
    );
  }

  Widget _buildAssistStage(
      BuildContext context, String uname, bool isOutgoingOnly) {
    return SingleChildScrollView(
      padding: const EdgeInsets.fromLTRB(32, 28, 32, 24),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Text(
            '远程连接与协助',
            style: TextStyle(
              fontSize: 22,
              fontWeight: FontWeight.w700,
              color: Color(0xFF0F172A),
            ),
          ),
          const SizedBox(height: 6),
          const Text(
            '输入对方设备识别码直接连接（自动优先 P2P 直连，云端智能保底）',
            style: TextStyle(fontSize: 13, color: Color(0xFF64748B)),
          ),
          const SizedBox(height: 20),
          Container(
            padding: const EdgeInsets.all(20),
            decoration: BoxDecoration(
              color: Colors.white,
              borderRadius: BorderRadius.circular(14),
              border: Border.all(color: const Color(0xFFE2E8F0)),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x0A0F172A),
                  blurRadius: 14,
                  offset: Offset(0, 4),
                ),
              ],
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Expanded(
                      child: TextField(
                        controller: _assistIdController,
                        decoration: InputDecoration(
                          hintText: '输入远程设备 ID（例如 160 220 497）',
                          filled: true,
                          fillColor: const Color(0xFFF8FAFC),
                          border: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(10),
                            borderSide:
                                const BorderSide(color: Color(0xFFE2E8F0)),
                          ),
                          enabledBorder: OutlineInputBorder(
                            borderRadius: BorderRadius.circular(10),
                            borderSide:
                                const BorderSide(color: Color(0xFFE2E8F0)),
                          ),
                        ),
                        onSubmitted: (val) {
                          final clean = val.replaceAll(' ', '').trim();
                          if (clean.isNotEmpty) connect(context, clean);
                        },
                      ),
                    ),
                    const SizedBox(width: 12),
                    ElevatedButton.icon(
                      style: ElevatedButton.styleFrom(
                        backgroundColor: const Color(0xFF2563EB),
                        foregroundColor: Colors.white,
                        elevation: 0,
                        padding: const EdgeInsets.symmetric(
                            horizontal: 22, vertical: 15),
                        shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10)),
                      ),
                      icon: const Icon(Icons.arrow_forward_rounded, size: 18),
                      label:
                          const Text('连接桌面', style: TextStyle(fontSize: 14)),
                      onPressed: () {
                        final clean = _assistIdController.text
                            .replaceAll(' ', '')
                            .trim();
                        if (clean.isEmpty) {
                          showToast('请先输入远程设备 ID');
                          return;
                        }
                        connect(context, clean);
                      },
                    ),
                  ],
                ),
                const SizedBox(height: 14),
                Wrap(
                  spacing: 10,
                  runSpacing: 8,
                  children: [
                    OutlinedButton.icon(
                      icon: const Icon(Icons.grid_view_rounded, size: 16),
                      label: const Text('查看全部设备列表'),
                      onPressed: () => setState(() => _navMode = 'all'),
                    ),
                    if (uname.isEmpty)
                      OutlinedButton.icon(
                        icon: const Icon(Icons.login_rounded, size: 16),
                        label: const Text('登录川岳账号'),
                        onPressed: () => loginDialog(),
                      ),
                  ],
                ),
              ],
            ),
          ),
          if (!isOutgoingOnly) ...[
            const SizedBox(height: 22),
            const Text(
              '本机受控信息',
              style: TextStyle(
                fontSize: 14,
                fontWeight: FontWeight.w600,
                color: Color(0xFF475569),
              ),
            ),
            const SizedBox(height: 10),
            _buildLocalDeviceCard(context),
          ],
        ],
      ),
    );
  }
}
"""
    ws_path = src / "flutter/lib/desktop/widgets/chuanyue_desktop_workspace.dart"
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    if not ws_path.exists() or (
        "ChuanyuePeerStore" not in ws_path.read_text(encoding="utf-8")
        and ws_path.read_text(encoding="utf-8") != desktop_ws
    ):
        ws_path.write_text(desktop_ws, encoding="utf-8")
        changed.append("flutter/lib/desktop/widgets/chuanyue_desktop_workspace.dart")

    # 3) 将 UU 风格桌面工作台接入 desktop_home_page.dart（并保留 6 秒后静默检查更新）
    edit("flutter/lib/desktop/pages/desktop_home_page.dart", [
        ("import 'package:flutter_hbb/common/widgets/custom_password.dart';",
         "import 'package:flutter_hbb/common/widgets/custom_password.dart';\nimport 'package:flutter_hbb/common/widgets/chuanyue_updater.dart';\nimport 'package:flutter_hbb/desktop/widgets/chuanyue_desktop_workspace.dart';"),
        ("""  Widget build(BuildContext context) {
    super.build(context);
    final isIncomingOnly = bind.isIncomingOnly();
    return _buildBlock(
        child: Row(""",
         """  Widget build(BuildContext context) {
    super.build(context);
    final isIncomingOnly = bind.isIncomingOnly();
    if (!isIncomingOnly) {
      return _buildBlock(child: const ChuanyueDesktopWorkspace());
    }
    return _buildBlock(
        child: Row("""),
        ("""    rustDeskWinManager.registerActiveWindowListener(onActiveWindowChanged);""",
         """    rustDeskWinManager.registerActiveWindowListener(onActiveWindowChanged);
    Future.delayed(const Duration(seconds: 6), () {
      if (mounted) checkChuanyueUpdate(context, silent: true);
    });"""),
    ], src)

    # 4) 手机端首页重构：UU 现代设备卡片首页 + 白底极简顶栏 + 纯控制端精简底部栏
    mobile_home = r"""import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/common/widgets/autocomplete.dart';
import 'package:flutter_hbb/common/widgets/login.dart';
import 'package:flutter_hbb/mobile/pages/home_page.dart';
import 'package:flutter_hbb/models/ab_model.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/peer_model.dart';
import 'package:flutter_hbb/models/platform_model.dart';
import 'package:get/get.dart';

class ChuanyueMobileHomeTab extends StatefulWidget implements PageShape {
  const ChuanyueMobileHomeTab({Key? key}) : super(key: key);

  @override
  final String title = '设备';

  @override
  final Widget icon = const Icon(Icons.devices_rounded);

  @override
  final List<Widget> appBarActions = const [];

  @override
  State<ChuanyueMobileHomeTab> createState() => _ChuanyueMobileHomeTabState();
}

class _ChuanyueMobileHomeTabState extends State<ChuanyueMobileHomeTab> {
  final AllPeersLoader _peersLoader = AllPeersLoader();
  final TextEditingController _idCtrl = TextEditingController();
  final Map<String, String> _aliasOverrides = {};
  Timer? _onlinePollTimer;

  @override
  void initState() {
    super.initState();
    _peersLoader.init(setState);
    _peersLoader.getAllPeers();
    _onlinePollTimer = Timer.periodic(const Duration(seconds: 8), (_) {
      if (!mounted) return;
      final ids = _collectPeers()
          .map((e) => e.id)
          .where((id) => id.isNotEmpty)
          .take(30)
          .toList();
      if (ids.isNotEmpty) {
        bind.queryOnlines(ids: ids);
      }
    });
  }

  @override
  void dispose() {
    _onlinePollTimer?.cancel();
    _peersLoader.clear();
    _idCtrl.dispose();
    super.dispose();
  }

  List<Peer> _collectPeers() {
    final map = <String, Peer>{};
    void addAll(Iterable<Peer> items) {
      for (final p in items) {
        if (p.id.isEmpty) continue;
        final cur = map[p.id];
        if (cur == null) {
          map[p.id] = Peer.copy(p);
        } else {
          final merged = Peer.copy(p.online && !cur.online ? p : cur);
          merged.online = cur.online || p.online;
          if (cur.alias.trim().isNotEmpty) {
            merged.alias = cur.alias;
          } else if (p.alias.trim().isNotEmpty) {
            merged.alias = p.alias;
          }
          map[p.id] = merged;
        }
      }
    }

    addAll(gFFI.abModel.allPeers());
    addAll(_peersLoader.peers);
    final list = map.values.toList();
    list.sort((a, b) {
      if (a.online != b.online) return a.online ? -1 : 1;
      return _displayPeerName(a).compareTo(_displayPeerName(b));
    });
    return list;
  }

  String _displayPeerName(Peer p) {
    if (_aliasOverrides.containsKey(p.id)) {
      final ov = (_aliasOverrides[p.id] ?? '').trim();
      if (ov.isNotEmpty) return ov;
      if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
      if (p.username.trim().isNotEmpty) return p.username.trim();
      return p.id;
    }
    if (p.alias.trim().isNotEmpty) return p.alias.trim();
    if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
    if (p.username.trim().isNotEmpty) return p.username.trim();
    return p.id;
  }

  IconData _platformIcon(Peer p) {
    final plat = p.platform.toLowerCase();
    if (plat.contains('android') || plat.contains('ios')) {
      return Icons.smartphone_rounded;
    }
    if (plat.contains('mac')) return Icons.laptop_mac_rounded;
    if (plat.contains('linux')) return Icons.dns_rounded;
    return Icons.desktop_windows_rounded;
  }

  void _quickConnect() {
    final id = _idCtrl.text.replaceAll(RegExp(r'\s+'), '');
    if (id.isEmpty) {
      showToast('请输入远程设备 ID');
      return;
    }
    FocusScope.of(context).unfocus();
    connect(context, id);
  }

  Future<void> _refreshAll() async {
    try {
      await gFFI.abModel.pullAb(force: ForcePullAb.listAndCurrent, quiet: false);
    } catch (_) {}
    _peersLoader.getAllPeers();
    final ids = _collectPeers().map((e) => e.id).where((e) => e.isNotEmpty).take(30).toList();
    if (ids.isNotEmpty) {
      bind.queryOnlines(ids: ids);
    }
  }

  Future<void> _showRenamePeerDialog(BuildContext context, Peer peer) async {
    var oldName = '';
    if (_aliasOverrides.containsKey(peer.id)) {
      oldName = (_aliasOverrides[peer.id] ?? '').trim();
    } else if (peer.alias.trim().isNotEmpty) {
      oldName = peer.alias.trim();
    } else {
      try {
        oldName = (await bind.mainGetPeerOption(id: peer.id, key: 'alias')).trim();
      } catch (_) {}
    }
    if (!mounted) return;
    final ctrl = TextEditingController(text: oldName);
    ctrl.selection = TextSelection(baseOffset: 0, extentOffset: oldName.length);

    final confirmed = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('修改设备备注'),
        content: Column(
          mainAxisSize: MainAxisSize.min,
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(
              '设备 ID：${peer.id}',
              style: const TextStyle(fontSize: 12.5, color: Color(0xFF64748B)),
            ),
            const SizedBox(height: 10),
            TextField(
              controller: ctrl,
              autofocus: true,
              decoration: const InputDecoration(
                hintText: '输入备注名称（留空恢复默认）',
                border: OutlineInputBorder(),
                isDense: true,
              ),
              onSubmitted: (v) => Navigator.of(ctx).pop(v.trim()),
            ),
          ],
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(null),
            child: const Text('取消'),
          ),
          ElevatedButton(
            onPressed: () => Navigator.of(ctx).pop(ctrl.text.trim()),
            child: const Text('保存'),
          ),
        ],
      ),
    );
    if (confirmed == null) return;
    final newName = confirmed.trim();
    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    try {
      if (gFFI.abModel.idContainByCurrent(peer.id)) {
        await gFFI.abModel.changeAlias(id: peer.id, alias: newName);
      } else {
        for (final ab in gFFI.abModel.addressbooks.values) {
          if (ab.canWrite() && ab.peers.any((e) => e.id == peer.id)) {
            await ab.changeAlias(id: peer.id, alias: newName);
            ab.peers.refresh();
          }
        }
      }
    } catch (_) {}
    try {
      await bind.mainSetPeerAlias(id: peer.id, alias: newName);
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}
    _peersLoader.getAllPeers();
    showToast(newName.isEmpty ? '已恢复默认设备名' : '已修改备注为：$newName');
  }

  @override
  Widget build(BuildContext context) {
    return Container(
      color: const Color(0xFFF4F6FA),
      child: Obx(() {
        final _ = gFFI.abModel.currentAbPeers.toList();
        final __ = gFFI.abModel.addressbooks.length;
        final uname = gFFI.userModel.userName.value.trim();
        final isLogged = uname.isNotEmpty;
        final peers = _collectPeers();

        return RefreshIndicator(
          onRefresh: _refreshAll,
          child: ListView(
            padding: const EdgeInsets.fromLTRB(14, 12, 14, 24),
            children: [
              // 顶部紧凑快速连接卡片
              Container(
                padding: const EdgeInsets.fromLTRB(14, 12, 12, 12),
                decoration: BoxDecoration(
                  color: Colors.white,
                  borderRadius: BorderRadius.circular(14),
                  border: Border.all(color: const Color(0xFFE2E8F0)),
                ),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      '快速连接其他电脑',
                      style: TextStyle(
                        fontSize: 12.5,
                        fontWeight: FontWeight.w600,
                        color: Color(0xFF475569),
                      ),
                    ),
                    const SizedBox(height: 8),
                    Row(
                      children: [
                        Expanded(
                          child: TextField(
                            controller: _idCtrl,
                            keyboardType: TextInputType.number,
                            inputFormatters: [
                              FilteringTextInputFormatter.allow(RegExp(r'[0-9\s]')),
                            ],
                            decoration: InputDecoration(
                              hintText: '输入 9 位识别码 (ID)',
                              hintStyle: const TextStyle(
                                  fontSize: 13.5, color: Color(0xFF94A3B8)),
                              filled: true,
                              fillColor: const Color(0xFFF8FAFC),
                              contentPadding: const EdgeInsets.symmetric(
                                  horizontal: 12, vertical: 10),
                              border: OutlineInputBorder(
                                borderRadius: BorderRadius.circular(10),
                                borderSide:
                                    const BorderSide(color: Color(0xFFE2E8F0)),
                              ),
                              enabledBorder: OutlineInputBorder(
                                borderRadius: BorderRadius.circular(10),
                                borderSide:
                                    const BorderSide(color: Color(0xFFE2E8F0)),
                              ),
                            ),
                            onSubmitted: (_) => _quickConnect(),
                          ),
                        ),
                        const SizedBox(width: 10),
                        ElevatedButton(
                          onPressed: _quickConnect,
                          style: ElevatedButton.styleFrom(
                            backgroundColor: const Color(0xFF2563EB),
                            foregroundColor: Colors.white,
                            padding: const EdgeInsets.symmetric(
                                horizontal: 18, vertical: 13),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(10),
                            ),
                            elevation: 0,
                          ),
                          child: const Text(
                            '连接',
                            style: TextStyle(
                                fontSize: 14, fontWeight: FontWeight.w600),
                          ),
                        ),
                      ],
                    ),
                  ],
                ),
              ),
              if (!isLogged) ...[
                const SizedBox(height: 12),
                InkWell(
                  onTap: () => loginDialog(),
                  borderRadius: BorderRadius.circular(14),
                  child: Container(
                    padding: const EdgeInsets.symmetric(
                        horizontal: 14, vertical: 12),
                    decoration: BoxDecoration(
                      color: const Color(0xFFEFF6FF),
                      borderRadius: BorderRadius.circular(14),
                      border: Border.all(color: const Color(0xFFBFDBFE)),
                    ),
                    child: const Row(
                      children: [
                        Icon(Icons.account_circle_outlined,
                            color: Color(0xFF2563EB), size: 22),
                        SizedBox(width: 10),
                        Expanded(
                          child: Text(
                            '登录川岳账号，同步公司所有设备与备注',
                            style: TextStyle(
                              fontSize: 13,
                              fontWeight: FontWeight.w600,
                              color: Color(0xFF1E40AF),
                            ),
                          ),
                        ),
                        Icon(Icons.chevron_right_rounded,
                            color: Color(0xFF2563EB)),
                      ],
                    ),
                  ),
                ),
              ],
              const SizedBox(height: 16),
              Row(
                children: [
                  Text(
                    '我的设备 (${peers.length})',
                    style: const TextStyle(
                      fontSize: 14,
                      fontWeight: FontWeight.w700,
                      color: Color(0xFF0F172A),
                    ),
                  ),
                  const Spacer(),
                  InkWell(
                    onTap: _refreshAll,
                    borderRadius: BorderRadius.circular(8),
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Icon(Icons.refresh_rounded,
                              size: 15, color: Color(0xFF2563EB)),
                          SizedBox(width: 4),
                          Text(
                            '刷新状态',
                            style: TextStyle(
                              fontSize: 12.5,
                              color: Color(0xFF2563EB),
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 8),
              if (peers.isEmpty)
                Container(
                  padding: const EdgeInsets.symmetric(vertical: 38),
                  alignment: Alignment.center,
                  decoration: BoxDecoration(
                    color: Colors.white,
                    borderRadius: BorderRadius.circular(14),
                    border: Border.all(color: const Color(0xFFE2E8F0)),
                  ),
                  child: const Text(
                    '暂无设备记录，请登录账号或在上方输入设备 ID',
                    style: TextStyle(fontSize: 13, color: Color(0xFF64748B)),
                  ),
                )
              else
                ...peers.map((peer) => _buildPeerCard(context, peer)),
            ],
          ),
        );
      }),
    );
  }

  Widget _buildPeerCard(BuildContext context, Peer peer) {
    final name = _displayPeerName(peer);
    final subParts = <String>['ID: ${peer.id}'];
    if (peer.hostname.trim().isNotEmpty && peer.hostname.trim() != name) {
      subParts.add(peer.hostname.trim());
    }
    return Container(
      margin: const EdgeInsets.only(bottom: 10),
      padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
      decoration: BoxDecoration(
        color: Colors.white,
        borderRadius: BorderRadius.circular(14),
        border: Border.all(
          color: peer.online
              ? const Color(0xFFCBD5E1)
              : const Color(0xFFE2E8F0),
        ),
        boxShadow: const [
          BoxShadow(
            color: Color(0x080F172A),
            blurRadius: 10,
            offset: Offset(0, 3),
          ),
        ],
      ),
      child: Column(
        children: [
          Row(
            children: [
              Container(
                width: 40,
                height: 40,
                decoration: BoxDecoration(
                  color: peer.online
                      ? const Color(0xFFEFF6FF)
                      : const Color(0xFFF1F5F9),
                  borderRadius: BorderRadius.circular(11),
                ),
                child: Icon(
                  _platformIcon(peer),
                  size: 22,
                  color: peer.online
                      ? const Color(0xFF2563EB)
                      : const Color(0xFF94A3B8),
                ),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    Row(
                      children: [
                        Container(
                          width: 7,
                          height: 7,
                          decoration: BoxDecoration(
                            color: peer.online
                                ? const Color(0xFF10B981)
                                : const Color(0xFFCBD5E1),
                            shape: BoxShape.circle,
                          ),
                        ),
                        const SizedBox(width: 6),
                        Expanded(
                          child: Text(
                            name,
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: TextStyle(
                              fontSize: 15.5,
                              fontWeight: FontWeight.w700,
                              color: peer.online
                                  ? const Color(0xFF0F172A)
                                  : const Color(0xFF64748B),
                            ),
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 3),
                    Text(
                      subParts.join(' · '),
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(
                        fontSize: 12,
                        color: Color(0xFF64748B),
                      ),
                    ),
                  ],
                ),
              ),
              IconButton(
                icon: const Icon(Icons.edit_outlined,
                    size: 19, color: Color(0xFF64748B)),
                tooltip: '修改备注',
                onPressed: () => _showRenamePeerDialog(context, peer),
              ),
            ],
          ),
          const SizedBox(height: 10),
          Row(
            children: [
              Expanded(
                flex: 2,
                child: ElevatedButton.icon(
                  onPressed: () => connect(context, peer.id),
                  icon: const Icon(Icons.desktop_windows_rounded, size: 16),
                  label: const Text('进入桌面',
                      style: TextStyle(
                          fontSize: 13.5, fontWeight: FontWeight.w600)),
                  style: ElevatedButton.styleFrom(
                    backgroundColor: peer.online
                        ? const Color(0xFF2563EB)
                        : const Color(0xFF64748B),
                    foregroundColor: Colors.white,
                    padding: const EdgeInsets.symmetric(vertical: 9),
                    elevation: 0,
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(10),
                    ),
                  ),
                ),
              ),
              const SizedBox(width: 8),
              Expanded(
                child: OutlinedButton.icon(
                  onPressed: () =>
                      connect(context, peer.id, isFileTransfer: true),
                  icon: const Icon(Icons.folder_outlined, size: 16),
                  label: const Text('传文件', style: TextStyle(fontSize: 13)),
                  style: OutlinedButton.styleFrom(
                    foregroundColor: const Color(0xFF334155),
                    side: const BorderSide(color: Color(0xFFE2E8F0)),
                    padding: const EdgeInsets.symmetric(vertical: 9),
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(10),
                    ),
                  ),
                ),
              ),
            ],
          ),
        ],
      ),
    );
  }
}
"""
    mob_home_path = src / "flutter/lib/mobile/widgets/chuanyue_mobile_home.dart"
    mob_home_path.parent.mkdir(parents=True, exist_ok=True)
    if not mob_home_path.exists() or (
        "ChuanyuePeerStore" not in mob_home_path.read_text(encoding="utf-8")
        and mob_home_path.read_text(encoding="utf-8") != mobile_home
    ):
        mob_home_path.write_text(mobile_home, encoding="utf-8")
        changed.append("flutter/lib/mobile/widgets/chuanyue_mobile_home.dart")

    home_edits = [
        ("import '../../common.dart';",
         "import '../../common.dart';\nimport '../../common/widgets/login.dart';\nimport '../../common/widgets/chuanyue_updater.dart';\nimport '../widgets/chuanyue_mobile_home.dart';"),
        ("""    if (!bind.isIncomingOnly()) {
      _pages.add(ConnectionPage(
        appBarActions: [],
      ));
    }""",
         """    if (!bind.isIncomingOnly()) {
      _pages.add(const ChuanyueMobileHomeTab());
    }"""),
        ("""  @override
  void initState() {
    super.initState();
    initPages();
  }""",
         """  @override
  void initState() {
    super.initState();
    initPages();
    Future.delayed(const Duration(seconds: 6), () {
      if (mounted) checkChuanyueUpdate(context, silent: true);
    });
  }"""),
        ("""          appBar: AppBar(
            centerTitle: true,
            title: appTitle(),
            actions: _pages.elementAt(_selectedIndex).appBarActions,
          ),""",
         """          appBar: AppBar(
            backgroundColor: Colors.white,
            foregroundColor: const Color(0xFF0F172A),
            elevation: 0,
            scrolledUnderElevation: 0,
            centerTitle: false,
            title: Row(
              children: [
                Flexible(child: appTitle()),
                const SizedBox(width: 6),
                Container(
                  padding:
                      const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                  decoration: BoxDecoration(
                    color: const Color(0xFFE0ECFF),
                    borderRadius: BorderRadius.circular(6),
                  ),
                  child: const Text(
                    kChuanyueVersionLabel,
                    style: TextStyle(
                      fontSize: 10,
                      color: Color(0xFF2563EB),
                      fontWeight: FontWeight.w600,
                    ),
                  ),
                ),
              ],
            ),
            actions: [
              ..._pages.elementAt(_selectedIndex).appBarActions,
              Obx(() {
                final uname = gFFI.userModel.userName.value.trim();
                final logged = uname.isNotEmpty;
                return Padding(
                  padding: const EdgeInsets.only(right: 10),
                  child: Center(
                    child: InkWell(
                      onTap: () => loginDialog(),
                      borderRadius: BorderRadius.circular(999),
                      child: Container(
                        padding: const EdgeInsets.symmetric(
                            horizontal: 12, vertical: 6),
                        decoration: BoxDecoration(
                          color: logged
                              ? const Color(0xFFF1F5F9)
                              : const Color(0xFF2563EB),
                          borderRadius: BorderRadius.circular(999),
                        ),
                        child: Row(
                          mainAxisSize: MainAxisSize.min,
                          children: [
                            if (logged)
                              Container(
                                width: 7,
                                height: 7,
                                margin: const EdgeInsets.only(right: 6),
                                decoration: const BoxDecoration(
                                  color: Color(0xFF10B981),
                                  shape: BoxShape.circle,
                                ),
                              )
                            else
                              const Padding(
                                padding: EdgeInsets.only(right: 4),
                                child: Icon(Icons.login_rounded,
                                    size: 14, color: Colors.white),
                              ),
                            Text(
                              logged ? uname : '登录',
                              style: TextStyle(
                                color: logged
                                    ? const Color(0xFF0F172A)
                                    : Colors.white,
                                fontSize: 12.5,
                                fontWeight: FontWeight.w600,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                );
              }),
            ],
            bottom: PreferredSize(
              preferredSize: const Size.fromHeight(1),
              child: Container(height: 1, color: const Color(0xFFE5EAF2)),
            ),
          ),"""),
        ("""          bottomNavigationBar: BottomNavigationBar(
            key: navigationBarKey,
            items: _pages
                .map((page) =>
                    BottomNavigationBarItem(icon: page.icon, label: page.title))
                .toList(),
            currentIndex: _selectedIndex,
            type: BottomNavigationBarType.fixed,
            selectedItemColor: MyTheme.accent, //
            unselectedItemColor: MyTheme.darkGray,""",
         """          bottomNavigationBar: BottomNavigationBar(
            key: navigationBarKey,
            backgroundColor: Colors.white,
            elevation: 8,
            items: _pages
                .map((page) =>
                    BottomNavigationBarItem(icon: page.icon, label: page.title))
                .toList(),
            currentIndex: _selectedIndex,
            type: BottomNavigationBarType.fixed,
            selectedItemColor: const Color(0xFF2563EB),
            unselectedItemColor: const Color(0xFF64748B),"""),
    ]
    if android_controller_only:
        home_edits.append((
            """    if (isAndroid && !bind.isOutgoingOnly()) {
      _chatPageTabIndex = _pages.length;
      _pages.addAll([ChatPage(type: ChatPageType.mobileMain), ServerPage()]);
    }""",
            """    // chuanyue controller-only: omit ChatPage and ServerPage tabs""",
        ))
    edit("flutter/lib/mobile/pages/home_page.dart", home_edits, src)

    # 5) 生成手机远控画面 UU 风格 UI 组件（v18：虚拟触控板 + 本地文本/语音与快捷指令 + 单手左右停靠侧栏 + 单设备偏好记忆）
    mobile_prefs = r"""import 'dart:convert';

import 'package:flutter_hbb/models/platform_model.dart';

class ChuanyueRemotePreferences {
  static const String keyTouchMode = 'cy_touch_mode';
  static const String keyRailSide = 'cy_rail_side';
  static const String keyTouchpadOpen = 'cy_touchpad_open';
  static const String keyTouchpadSpeed = 'cy_touchpad_speed';
  static const String keyLandMouseOpen = 'cy_land_mouse_open';
  static const String keyLandTouchpadOpen = 'cy_land_touchpad_open';
  static const String keyQuickCommands = 'cy_quick_commands_v1';

  static const List<String> defaultQuickCommands = [
    '继续执行',
    '检查报错并修复',
    '总结当前进度',
    '编译并验证',
    '先别发布，等我确认',
    '暂停操作',
  ];

  static String _getPeer(String peerId, String key) {
    if (peerId.isEmpty) return '';
    try {
      return bind.mainGetPeerFlutterOptionSync(id: peerId, k: key);
    } catch (_) {
      return '';
    }
  }

  static void _setPeer(String peerId, String key, String value) {
    if (peerId.isEmpty) return;
    try {
      bind.mainSetPeerFlutterOptionSync(id: peerId, k: key, v: value);
    } catch (_) {}
  }

  /// 返回 true=屏幕触控，false=鼠标指针，null=未设置
  static bool? getTouchMode(String peerId) {
    final v = _getPeer(peerId, keyTouchMode);
    if (v == 'Y') return true;
    if (v == 'N') return false;
    return null;
  }

  static void setTouchMode(String peerId, bool isTouch) {
    _setPeer(peerId, keyTouchMode, isTouch ? 'Y' : 'N');
  }

  /// 横屏工具栏停靠侧：true=左侧，false=右侧（默认）
  static bool getRailDockLeft(String peerId) {
    return _getPeer(peerId, keyRailSide) == 'left';
  }

  static void setRailDockLeft(String peerId, bool dockLeft) {
    _setPeer(peerId, keyRailSide, dockLeft ? 'left' : 'right');
  }

  /// 竖屏虚拟触控板默认展开状态：未设置时默认 true
  static bool getTouchpadOpen(String peerId) {
    final v = _getPeer(peerId, keyTouchpadOpen);
    if (v == 'N') return false;
    return true;
  }

  static void setTouchpadOpen(String peerId, bool open) {
    _setPeer(peerId, keyTouchpadOpen, open ? 'Y' : 'N');
  }

  /// 触控板灵敏度：0.8（精细）/ 1.2（标准，默认）/ 1.8（快速）
  static double getTouchpadSpeed(String peerId) {
    final raw = _getPeer(peerId, keyTouchpadSpeed);
    final parsed = double.tryParse(raw);
    if (parsed == null) return 1.2;
    if (parsed <= 0.9) return 0.8;
    if (parsed >= 1.6) return 1.8;
    return 1.2;
  }

  static void setTouchpadSpeed(String peerId, double speed) {
    _setPeer(peerId, keyTouchpadSpeed, speed.toStringAsFixed(1));
  }

  /// 横屏悬浮滚轮 + 鼠键胶囊开关：未设置时默认 true（一横屏即可直接滚屏/点左右键）
  static bool getLandMouseOpen(String peerId) {
    final v = _getPeer(peerId, keyLandMouseOpen);
    if (v == 'N') return false;
    return true;
  }

  static void setLandMouseOpen(String peerId, bool open) {
    _setPeer(peerId, keyLandMouseOpen, open ? 'Y' : 'N');
  }

  /// 横屏悬浮半透明触控板开关：未设置时默认 false（避免遮挡横屏画面，点侧栏一键呼出）
  static bool getLandTouchpadOpen(String peerId) {
    return _getPeer(peerId, keyLandTouchpadOpen) == 'Y';
  }

  static void setLandTouchpadOpen(String peerId, bool open) {
    _setPeer(peerId, keyLandTouchpadOpen, open ? 'Y' : 'N');
  }

  static List<String> getQuickCommands() {
    try {
      final raw = bind.mainGetLocalOption(key: keyQuickCommands);
      if (raw.trim().isEmpty) return List<String>.from(defaultQuickCommands);
      final decoded = jsonDecode(raw);
      if (decoded is List) {
        final items = decoded
            .map((e) => e.toString().trim())
            .where((e) => e.isNotEmpty)
            .toList();
        if (items.isNotEmpty) return items;
      }
    } catch (_) {}
    return List<String>.from(defaultQuickCommands);
  }

  static void setQuickCommands(List<String> commands) {
    final clean = commands
        .map((e) => e.trim())
        .where((e) => e.isNotEmpty)
        .toList();
    try {
      bind.mainSetLocalOption(
        key: keyQuickCommands,
        value: jsonEncode(clean.isEmpty ? defaultQuickCommands : clean),
      );
    } catch (_) {}
  }

  static List<String> resetQuickCommands() {
    final defaults = List<String>.from(defaultQuickCommands);
    setQuickCommands(defaults);
    return defaults;
  }
}
"""
    prefs_path = src / "flutter/lib/mobile/widgets/chuanyue_remote_preferences.dart"
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    if not prefs_path.exists() or (
        "keyDraftHistory" not in prefs_path.read_text(encoding="utf-8")
        and prefs_path.read_text(encoding="utf-8") != mobile_prefs
    ):
        prefs_path.write_text(mobile_prefs, encoding="utf-8")
        changed.append("flutter/lib/mobile/widgets/chuanyue_remote_preferences.dart")

    mobile_touchpad = r"""import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_hbb/models/input_model.dart';
import 'package:flutter_hbb/models/model.dart';

class ChuanyueVirtualTouchpad extends StatefulWidget {
  final FFI ffi;
  final double speed;
  final ValueChanged<double> onSpeedChanged;
  final VoidCallback onCollapse;
  final bool floating;

  const ChuanyueVirtualTouchpad({
    Key? key,
    required this.ffi,
    required this.speed,
    required this.onSpeedChanged,
    required this.onCollapse,
    this.floating = false,
  }) : super(key: key);

  @override
  State<ChuanyueVirtualTouchpad> createState() =>
      _ChuanyueVirtualTouchpadState();
}

class _ChuanyueVirtualTouchpadState extends State<ChuanyueVirtualTouchpad>
    with WidgetsBindingObserver {
  final Map<int, Offset> _pointers = {};
  DateTime? _gestureStart;
  double _totalMove = 0;
  int _maxPointers = 0;
  double _scrollAccum = 0;
  double _stripScrollAccum = 0;
  bool _dragLocked = false;
  bool _leftPressed = false;
  bool _rightPressed = false;

  bool get _canInput =>
      !widget.ffi.ffiModel.viewOnly && widget.ffi.ffiModel.keyboard;

  String get _speedLabel {
    if (widget.speed <= 0.9) return '精细 0.8x';
    if (widget.speed >= 1.6) return '快速 1.8x';
    return '标准 1.2x';
  }

  void _cycleSpeed() {
    if (widget.speed <= 0.9) {
      widget.onSpeedChanged(1.2);
    } else if (widget.speed >= 1.6) {
      widget.onSpeedChanged(0.8);
    } else {
      widget.onSpeedChanged(1.8);
    }
  }

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state != AppLifecycleState.resumed && (_dragLocked || _leftPressed)) {
      try {
        widget.ffi.inputModel.tapUp(MouseButtons.left);
      } catch (_) {}
      if (mounted) {
        setState(() {
          _dragLocked = false;
          _leftPressed = false;
        });
      } else {
        _dragLocked = false;
        _leftPressed = false;
      }
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    // 防止离开页面或收起触控板时左键卡死
    if (_dragLocked || _leftPressed) {
      try {
        widget.ffi.inputModel.tapUp(MouseButtons.left);
      } catch (_) {}
      _dragLocked = false;
      _leftPressed = false;
    }
    super.dispose();
  }

  void _ensureCursorInitialized() {
    final pos = widget.ffi.cursorModel.offset;
    if (pos.dx < -1000 || pos.dy < -1000) {
      widget.ffi.cursorModel.reset();
    }
  }

  void _toggleDragLock() {
    if (!_canInput) return;
    setState(() {
      _dragLocked = !_dragLocked;
    });
    if (_dragLocked) {
      widget.ffi.inputModel.tapDown(MouseButtons.left);
    } else {
      widget.ffi.inputModel.tapUp(MouseButtons.left);
    }
  }

  void _onPadPointerDown(PointerDownEvent e) {
    if (_pointers.isEmpty) {
      _gestureStart = DateTime.now();
      _totalMove = 0;
      _maxPointers = 0;
      _scrollAccum = 0;
    }
    _pointers[e.pointer] = e.localPosition;
    if (_pointers.length > _maxPointers) {
      _maxPointers = _pointers.length;
    }
  }

  void _onPadPointerMove(PointerMoveEvent e) {
    final prev = _pointers[e.pointer];
    if (prev == null) return;
    final delta = e.localPosition - prev;
    _pointers[e.pointer] = e.localPosition;
    _totalMove += delta.distance;

    if (!_canInput) return;

    if (_pointers.length == 1 && _maxPointers == 1) {
      _ensureCursorInitialized();
      // 轻度速度曲线：慢速精细，快速扫动 1.4x 加速
      final accel = delta.distance > 12.0 ? 1.4 : 1.0;
      final mult = widget.speed * accel;
      widget.ffi.cursorModel.updatePan(
        Offset(delta.dx * mult, delta.dy * mult),
        Offset.zero,
        false,
      );
    } else if (_pointers.length >= 2) {
      _scrollAccum += delta.dy / math.max(1, _pointers.length);
      const threshold = 14.0;
      while (_scrollAccum.abs() >= threshold) {
        final step = _scrollAccum > 0 ? 1 : -1;
        _scrollAccum -= step * threshold;
        widget.ffi.inputModel.scroll(step);
      }
    }
  }

  void _onPadPointerUp(PointerEvent e) {
    _pointers.remove(e.pointer);
    if (_pointers.isNotEmpty) return;

    final start = _gestureStart;
    _gestureStart = null;
    if (!_canInput || start == null) return;

    final elapsedMs = DateTime.now().difference(start).inMilliseconds;
    if (_maxPointers == 1 && elapsedMs < 220 && _totalMove < 10.0) {
      if (_dragLocked) {
        setState(() => _dragLocked = false);
        widget.ffi.inputModel.tapUp(MouseButtons.left);
      } else {
        widget.ffi.inputModel.tap(MouseButtons.left);
      }
    } else if (_maxPointers == 2 && elapsedMs < 260 && _totalMove < 14.0) {
      widget.ffi.inputModel.tap(MouseButtons.right);
    }
  }

  void _onStripMove(PointerMoveEvent e) {
    if (!_canInput) return;
    _stripScrollAccum += e.delta.dy;
    const threshold = 14.0;
    while (_stripScrollAccum.abs() >= threshold) {
      final step = _stripScrollAccum > 0 ? 1 : -1;
      _stripScrollAccum -= step * threshold;
      widget.ffi.inputModel.scroll(step);
    }
  }

  @override
  Widget build(BuildContext context) {
    final sz = MediaQuery.of(context).size;
    final padWidth = widget.floating
        ? math.min(316.0, math.max(240.0, sz.width * 0.42))
        : null;
    final padHeight = widget.floating
        ? math.min(184.0, math.max(146.0, sz.height * 0.46))
        : math.min(228.0, math.max(168.0, sz.height * 0.27));

    return Container(
      width: padWidth,
      height: padHeight,
      decoration: widget.floating
          ? BoxDecoration(
              color: const Color(0xC80E121B),
              borderRadius: BorderRadius.circular(14),
              border: Border.all(color: const Color(0x38FFFFFF), width: 0.9),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x55000000),
                  blurRadius: 14,
                  offset: Offset(0, 4),
                ),
              ],
            )
          : const BoxDecoration(
              color: Color(0xF00E121B),
              border: Border(
                top: BorderSide(color: Color(0x2BFFFFFF), width: 0.8),
              ),
            ),
      child: Column(
        children: [
          // 顶部控制条（32px）
          SizedBox(
            height: 32,
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 10),
              child: Row(
                children: [
                  const Icon(Icons.mouse_outlined,
                      size: 14, color: Color(0xFF94A3B8)),
                  const SizedBox(width: 5),
                  const Text(
                    '虚拟触控板',
                    style: TextStyle(
                      color: Color(0xFFCBD5E1),
                      fontSize: 11.5,
                      fontWeight: FontWeight.w500,
                    ),
                  ),
                  const SizedBox(width: 6),
                  const Expanded(
                    child: Text(
                      '单指移鼠·双指滚屏/右键',
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        color: Color(0xFF64748B),
                        fontSize: 10,
                      ),
                    ),
                  ),
                  InkWell(
                    onTap: _cycleSpeed,
                    borderRadius: BorderRadius.circular(999),
                    child: Container(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 8, vertical: 3),
                      decoration: BoxDecoration(
                        color: const Color(0xFF1F2737),
                        borderRadius: BorderRadius.circular(999),
                        border: Border.all(
                            color: const Color(0xFF334155), width: 0.7),
                      ),
                      child: Text(
                        _speedLabel,
                        style: const TextStyle(
                          color: Color(0xFF93C5FD),
                          fontSize: 10.5,
                          fontWeight: FontWeight.w500,
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 4),
                  InkWell(
                    onTap: widget.onCollapse,
                    borderRadius: BorderRadius.circular(8),
                    child: const Padding(
                      padding: EdgeInsets.all(3),
                      child: Icon(
                        Icons.keyboard_arrow_down_rounded,
                        color: Color(0xFF94A3B8),
                        size: 20,
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
          // 中间主触控区 + 右侧独立滚轮滑条
          Expanded(
            child: Padding(
              padding: const EdgeInsets.fromLTRB(8, 2, 8, 6),
              child: Row(
                children: [
                  Expanded(
                    child: Listener(
                      behavior: HitTestBehavior.opaque,
                      onPointerDown: _onPadPointerDown,
                      onPointerMove: _onPadPointerMove,
                      onPointerUp: _onPadPointerUp,
                      onPointerCancel: _onPadPointerUp,
                      child: Container(
                        decoration: BoxDecoration(
                          color: const Color(0xFF161C29),
                          borderRadius: BorderRadius.circular(12),
                          border: Border.all(
                            color: _dragLocked
                                ? const Color(0xFF3B82F6)
                                : const Color(0xFF283246),
                            width: _dragLocked ? 1.2 : 0.8,
                          ),
                        ),
                        child: Center(
                          child: Column(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Icon(
                                _dragLocked
                                    ? Icons.open_with_rounded
                                    : Icons.touch_app_outlined,
                                color: _dragLocked
                                    ? const Color(0xFF60A5FA)
                                    : const Color(0xFF334155),
                                size: 22,
                              ),
                              const SizedBox(height: 3),
                              Text(
                                _dragLocked
                                    ? '拖动锁已开启 · 滑动可框选/拖拽窗口'
                                    : '单指移动光标 · 轻点左键',
                                style: TextStyle(
                                  color: _dragLocked
                                      ? const Color(0xFF93C5FD)
                                      : const Color(0xFF475569),
                                  fontSize: 10.5,
                                ),
                              ),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 6),
                  SizedBox(
                    width: 36,
                    child: Listener(
                      behavior: HitTestBehavior.opaque,
                      onPointerDown: (_) => _stripScrollAccum = 0,
                      onPointerMove: _onStripMove,
                      child: Container(
                        decoration: BoxDecoration(
                          color: const Color(0xFF1A2233),
                          borderRadius: BorderRadius.circular(10),
                          border: Border.all(
                            color: const Color(0xFF2A354B),
                            width: 0.8,
                          ),
                        ),
                        child: const Column(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            Icon(Icons.keyboard_arrow_up_rounded,
                                color: Color(0xFF64748B), size: 16),
                            SizedBox(height: 2),
                            Text(
                              '滚\n轮',
                              textAlign: TextAlign.center,
                              style: TextStyle(
                                color: Color(0xFF94A3B8),
                                fontSize: 10,
                                height: 1.25,
                              ),
                            ),
                            SizedBox(height: 2),
                            Icon(Icons.keyboard_arrow_down_rounded,
                                color: Color(0xFF64748B), size: 16),
                          ],
                        ),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
          // 底部独立按键栏（40px）
          SizedBox(
            height: 40,
            child: Padding(
              padding: const EdgeInsets.fromLTRB(8, 0, 8, 6),
              child: Row(
                children: [
                  Expanded(
                    child: GestureDetector(
                      onTapDown: (_) {
                        if (!_canInput) return;
                        setState(() => _leftPressed = true);
                        widget.ffi.inputModel.tapDown(MouseButtons.left);
                      },
                      onTapUp: (_) {
                        if (!_canInput) return;
                        setState(() => _leftPressed = false);
                        widget.ffi.inputModel.tapUp(MouseButtons.left);
                      },
                      onTapCancel: () {
                        if (!_leftPressed) return;
                        setState(() => _leftPressed = false);
                        widget.ffi.inputModel.tapUp(MouseButtons.left);
                      },
                      child: Container(
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: _leftPressed
                              ? const Color(0xFF2563EB)
                              : const Color(0xFF222B3C),
                          borderRadius: BorderRadius.circular(9),
                          border: Border.all(
                            color: const Color(0xFF334155),
                            width: 0.7,
                          ),
                        ),
                        child: const Text(
                          '左键',
                          style: TextStyle(
                            color: Colors.white,
                            fontSize: 12,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 6),
                  Expanded(
                    child: InkWell(
                      onTap: _toggleDragLock,
                      borderRadius: BorderRadius.circular(9),
                      child: Container(
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: _dragLocked
                              ? const Color(0xFF2563EB)
                              : const Color(0xFF222B3C),
                          borderRadius: BorderRadius.circular(9),
                          border: Border.all(
                            color: _dragLocked
                                ? const Color(0xFF60A5FA)
                                : const Color(0xFF334155),
                            width: _dragLocked ? 1.0 : 0.7,
                          ),
                        ),
                        child: Row(
                          mainAxisAlignment: MainAxisAlignment.center,
                          children: [
                            Icon(
                              _dragLocked
                                  ? Icons.lock_rounded
                                  : Icons.lock_open_rounded,
                              size: 13,
                              color: Colors.white,
                            ),
                            const SizedBox(width: 4),
                            Text(
                              _dragLocked ? '已锁左键' : '拖动锁',
                              style: const TextStyle(
                                color: Colors.white,
                                fontSize: 12,
                                fontWeight: FontWeight.w500,
                              ),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 6),
                  Expanded(
                    child: GestureDetector(
                      onTapDown: (_) {
                        if (!_canInput) return;
                        setState(() => _rightPressed = true);
                      },
                      onTapUp: (_) {
                        if (!_canInput) return;
                        setState(() => _rightPressed = false);
                        widget.ffi.inputModel.tap(MouseButtons.right);
                      },
                      onTapCancel: () {
                        if (_rightPressed) {
                          setState(() => _rightPressed = false);
                        }
                      },
                      child: Container(
                        alignment: Alignment.center,
                        decoration: BoxDecoration(
                          color: _rightPressed
                              ? const Color(0xFF2563EB)
                              : const Color(0xFF222B3C),
                          borderRadius: BorderRadius.circular(9),
                          border: Border.all(
                            color: const Color(0xFF334155),
                            width: 0.7,
                          ),
                        ),
                        child: const Text(
                          '右键',
                          style: TextStyle(
                            color: Colors.white,
                            fontSize: 12,
                            fontWeight: FontWeight.w500,
                          ),
                        ),
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}

/// 横屏轻量悬浮竖向滚轮滑条（半透明、停靠在侧栏对侧边缘，绝不挡住桌面中心）
class ChuanyueLandscapeScrollStrip extends StatefulWidget {
  final FFI ffi;

  const ChuanyueLandscapeScrollStrip({
    Key? key,
    required this.ffi,
  }) : super(key: key);

  @override
  State<ChuanyueLandscapeScrollStrip> createState() =>
      _ChuanyueLandscapeScrollStripState();
}

class _ChuanyueLandscapeScrollStripState
    extends State<ChuanyueLandscapeScrollStrip> {
  double _accum = 0;

  bool get _canInput =>
      !widget.ffi.ffiModel.viewOnly && widget.ffi.ffiModel.keyboard;

  void _onMove(PointerMoveEvent e) {
    if (!_canInput) return;
    _accum += e.delta.dy;
    const threshold = 12.0;
    while (_accum.abs() >= threshold) {
      final step = _accum > 0 ? 1 : -1;
      _accum -= step * threshold;
      widget.ffi.inputModel.scroll(step);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Container(
      width: 42,
      height: 156,
      decoration: BoxDecoration(
        color: const Color(0xA6101520),
        borderRadius: BorderRadius.circular(14),
        border: Border.all(color: Colors.white24, width: 0.9),
        boxShadow: const [
          BoxShadow(
            color: Color(0x44000000),
            blurRadius: 10,
            offset: Offset(0, 3),
          ),
        ],
      ),
      child: Column(
        children: [
          InkWell(
            onTap: () {
              if (_canInput) widget.ffi.inputModel.scroll(-2);
            },
            borderRadius: const BorderRadius.vertical(top: Radius.circular(14)),
            child: const SizedBox(
              width: 42,
              height: 32,
              child: Icon(Icons.keyboard_arrow_up_rounded,
                  color: Colors.white70, size: 22),
            ),
          ),
          Expanded(
            child: Listener(
              behavior: HitTestBehavior.opaque,
              onPointerDown: (_) => _accum = 0,
              onPointerMove: _onMove,
              child: const Center(
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(Icons.unfold_more_rounded,
                        color: Color(0xFF93C5FD), size: 18),
                    SizedBox(height: 2),
                    Text(
                      '滚\n轮',
                      textAlign: TextAlign.center,
                      style: TextStyle(
                        color: Color(0xFFE2E8F0),
                        fontSize: 10.5,
                        height: 1.2,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ],
                ),
              ),
            ),
          ),
          InkWell(
            onTap: () {
              if (_canInput) widget.ffi.inputModel.scroll(2);
            },
            borderRadius:
                const BorderRadius.vertical(bottom: Radius.circular(14)),
            child: const SizedBox(
              width: 42,
              height: 32,
              child: Icon(Icons.keyboard_arrow_down_rounded,
                  color: Colors.white70, size: 22),
            ),
          ),
        ],
      ),
    );
  }
}

/// 横屏轻量悬浮鼠键胶囊（左键 / 拖动锁 / 右键，半透明停靠在侧栏对侧底部）
class ChuanyueLandscapeMouseCapsule extends StatefulWidget {
  final FFI ffi;

  const ChuanyueLandscapeMouseCapsule({
    Key? key,
    required this.ffi,
  }) : super(key: key);

  @override
  State<ChuanyueLandscapeMouseCapsule> createState() =>
      _ChuanyueLandscapeMouseCapsuleState();
}

class _ChuanyueLandscapeMouseCapsuleState
    extends State<ChuanyueLandscapeMouseCapsule> {
  bool _dragLocked = false;
  bool _leftPressed = false;
  bool _rightPressed = false;

  bool get _canInput =>
      !widget.ffi.ffiModel.viewOnly && widget.ffi.ffiModel.keyboard;

  @override
  void dispose() {
    if (_dragLocked || _leftPressed) {
      try {
        widget.ffi.inputModel.tapUp(MouseButtons.left);
      } catch (_) {}
      _dragLocked = false;
      _leftPressed = false;
    }
    super.dispose();
  }

  void _toggleDragLock() {
    if (!_canInput) return;
    setState(() => _dragLocked = !_dragLocked);
    if (_dragLocked) {
      widget.ffi.inputModel.tapDown(MouseButtons.left);
    } else {
      widget.ffi.inputModel.tapUp(MouseButtons.left);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Material(
      color: Colors.transparent,
      child: Container(
        height: 40,
        padding: const EdgeInsets.symmetric(horizontal: 5, vertical: 4),
        decoration: BoxDecoration(
          color: const Color(0xB8101520),
          borderRadius: BorderRadius.circular(12),
          border: Border.all(color: Colors.white24, width: 0.9),
          boxShadow: const [
            BoxShadow(
              color: Color(0x44000000),
              blurRadius: 10,
              offset: Offset(0, 3),
            ),
          ],
        ),
        child: Row(
          mainAxisSize: MainAxisSize.min,
          children: [
            GestureDetector(
              onTapDown: (_) {
                if (!_canInput) return;
                setState(() => _leftPressed = true);
                widget.ffi.inputModel.tapDown(MouseButtons.left);
              },
              onTapUp: (_) {
                if (!_canInput) return;
                setState(() => _leftPressed = false);
                widget.ffi.inputModel.tapUp(MouseButtons.left);
              },
              onTapCancel: () {
                if (!_leftPressed) return;
                setState(() => _leftPressed = false);
                widget.ffi.inputModel.tapUp(MouseButtons.left);
              },
              child: Container(
                width: 58,
                alignment: Alignment.center,
                decoration: BoxDecoration(
                  color: _leftPressed
                      ? const Color(0xFF2563EB)
                      : const Color(0xFF232C3F),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: const Color(0xFF334155), width: 0.7),
                ),
                child: const Text(
                  '左键',
                  style: TextStyle(
                    color: Colors.white,
                    fontSize: 12,
                    fontWeight: FontWeight.w500,
                  ),
                ),
              ),
            ),
            const SizedBox(width: 5),
            InkWell(
              onTap: _toggleDragLock,
              borderRadius: BorderRadius.circular(8),
              child: Container(
                padding: const EdgeInsets.symmetric(horizontal: 10),
                alignment: Alignment.center,
                decoration: BoxDecoration(
                  color: _dragLocked
                      ? const Color(0xFF2563EB)
                      : const Color(0xFF232C3F),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(
                    color: _dragLocked
                        ? const Color(0xFF60A5FA)
                        : const Color(0xFF334155),
                    width: _dragLocked ? 1.0 : 0.7,
                  ),
                ),
                child: Row(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(
                      _dragLocked
                          ? Icons.lock_rounded
                          : Icons.lock_open_rounded,
                      size: 13,
                      color: Colors.white,
                    ),
                    const SizedBox(width: 3),
                    Text(
                      _dragLocked ? '已锁' : '拖动',
                      style: const TextStyle(
                        color: Colors.white,
                        fontSize: 12,
                        fontWeight: FontWeight.w500,
                      ),
                    ),
                  ],
                ),
              ),
            ),
            const SizedBox(width: 5),
            GestureDetector(
              onTapDown: (_) {
                if (!_canInput) return;
                setState(() => _rightPressed = true);
              },
              onTapUp: (_) {
                if (!_canInput) return;
                setState(() => _rightPressed = false);
                widget.ffi.inputModel.tap(MouseButtons.right);
              },
              onTapCancel: () {
                if (_rightPressed) {
                  setState(() => _rightPressed = false);
                }
              },
              child: Container(
                width: 58,
                alignment: Alignment.center,
                decoration: BoxDecoration(
                  color: _rightPressed
                      ? const Color(0xFF2563EB)
                      : const Color(0xFF232C3F),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: const Color(0xFF334155), width: 0.7),
                ),
                child: const Text(
                  '右键',
                  style: TextStyle(
                    color: Colors.white,
                    fontSize: 12,
                    fontWeight: FontWeight.w500,
                  ),
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}
"""
    touchpad_path = src / "flutter/lib/mobile/widgets/chuanyue_touchpad.dart"
    touchpad_path.parent.mkdir(parents=True, exist_ok=True)
    if not touchpad_path.exists() or (
        "expandHeight" not in touchpad_path.read_text(encoding="utf-8")
        and touchpad_path.read_text(encoding="utf-8") != mobile_touchpad
    ):
        touchpad_path.write_text(mobile_touchpad, encoding="utf-8")
        changed.append("flutter/lib/mobile/widgets/chuanyue_touchpad.dart")

    mobile_text_sender = r"""import 'package:flutter/material.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/platform_model.dart';

import 'chuanyue_remote_preferences.dart';

void showChuanyueTextSenderSheet({
  required BuildContext context,
  required FFI ffi,
  required SessionID sessionId,
  required void Function(String keyName) onInputKey,
  required void Function(String keyName, {bool ctrl, bool alt, bool command})
      onSendCombo,
}) {
  showModalBottomSheet<void>(
    context: context,
    isScrollControlled: true,
    backgroundColor: Colors.transparent,
    builder: (ctx) => _ChuanyueTextSenderSheet(
      ffi: ffi,
      sessionId: sessionId,
      onInputKey: onInputKey,
      onSendCombo: onSendCombo,
    ),
  );
}

class _ChuanyueTextSenderSheet extends StatefulWidget {
  final FFI ffi;
  final SessionID sessionId;
  final void Function(String keyName) onInputKey;
  final void Function(String keyName, {bool ctrl, bool alt, bool command})
      onSendCombo;

  const _ChuanyueTextSenderSheet({
    Key? key,
    required this.ffi,
    required this.sessionId,
    required this.onInputKey,
    required this.onSendCombo,
  }) : super(key: key);

  @override
  State<_ChuanyueTextSenderSheet> createState() =>
      _ChuanyueTextSenderSheetState();
}

class _ChuanyueTextSenderSheetState extends State<_ChuanyueTextSenderSheet> {
  final TextEditingController _controller = TextEditingController();
  final FocusNode _focusNode = FocusNode();
  List<String> _commands = [];
  bool _sending = false;

  @override
  void initState() {
    super.initState();
    _commands = ChuanyueRemotePreferences.getQuickCommands();
  }

  @override
  void dispose() {
    _controller.dispose();
    _focusNode.dispose();
    super.dispose();
  }

  Future<void> _sendText({required bool pressEnter}) async {
    final text = _controller.text;
    if (text.trim().isEmpty && !pressEnter) {
      showToast('请先输入文字或点选快捷指令');
      return;
    }
    if (!widget.ffi.ffiModel.keyboard || widget.ffi.ffiModel.viewOnly) {
      showToast('当前会话无键盘输入权限');
      return;
    }
    if (_sending) return;
    setState(() => _sending = true);
    try {
      if (text.isNotEmpty) {
        final lines = text.replaceAll('\r\n', '\n').replaceAll('\r', '\n').split('\n');
        for (int i = 0; i < lines.length; i++) {
          if (lines[i].isNotEmpty) {
            await bind.sessionInputString(
              sessionId: widget.sessionId,
              value: lines[i],
            );
          }
          if (i < lines.length - 1) {
            // 多行之间使用 Shift+Enter 换行，避免误提前提交
            await bind.sessionInputKey(
              sessionId: widget.sessionId,
              name: 'VK_RETURN',
              down: false,
              press: true,
              alt: false,
              ctrl: false,
              shift: true,
              command: false,
            );
            await Future.delayed(const Duration(milliseconds: 25));
          }
        }
      }
      if (pressEnter) {
        await Future.delayed(const Duration(milliseconds: 60));
        widget.onInputKey('VK_RETURN');
      }
      _controller.clear();
      showToast(pressEnter ? '已发送并回车' : '已发送文字');
    } catch (e) {
      showToast('发送失败：$e');
    } finally {
      if (mounted) {
        setState(() => _sending = false);
      }
    }
  }

  Future<void> _openManageCommands() async {
    final addCtrl = TextEditingController();
    await showDialog<void>(
      context: context,
      builder: (dCtx) {
        return StatefulBuilder(
          builder: (dCtx, setDialogState) {
            return AlertDialog(
              backgroundColor: const Color(0xFF1E2430),
              title: const Text(
                '管理快捷指令',
                style: TextStyle(color: Colors.white, fontSize: 16),
              ),
              content: SizedBox(
                width: double.maxFinite,
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Row(
                      children: [
                        Expanded(
                          child: TextField(
                            controller: addCtrl,
                            style: const TextStyle(
                                color: Colors.white, fontSize: 13.5),
                            decoration: InputDecoration(
                              hintText: '输入新指令（如：再检查一遍）',
                              hintStyle: const TextStyle(
                                  color: Color(0xFF64748B), fontSize: 12.5),
                              filled: true,
                              fillColor: const Color(0xFF121620),
                              isDense: true,
                              contentPadding: const EdgeInsets.symmetric(
                                  horizontal: 10, vertical: 10),
                              border: OutlineInputBorder(
                                borderRadius: BorderRadius.circular(8),
                                borderSide: BorderSide.none,
                              ),
                            ),
                          ),
                        ),
                        const SizedBox(width: 8),
                        ElevatedButton(
                          style: ElevatedButton.styleFrom(
                            backgroundColor: const Color(0xFF2563EB),
                            foregroundColor: Colors.white,
                            padding: const EdgeInsets.symmetric(
                                horizontal: 12, vertical: 10),
                          ),
                          onPressed: () {
                            final v = addCtrl.text.trim();
                            if (v.isEmpty) return;
                            if (!_commands.contains(v)) {
                              _commands.add(v);
                              ChuanyueRemotePreferences.setQuickCommands(
                                  _commands);
                              setDialogState(() {});
                              setState(() {});
                            }
                            addCtrl.clear();
                          },
                          child: const Text('添加'),
                        ),
                      ],
                    ),
                    const SizedBox(height: 10),
                    ConstrainedBox(
                      constraints: const BoxConstraints(maxHeight: 220),
                      child: ListView.builder(
                        shrinkWrap: true,
                        itemCount: _commands.length,
                        itemBuilder: (_, idx) {
                          final item = _commands[idx];
                          return ListTile(
                            dense: true,
                            contentPadding: EdgeInsets.zero,
                            title: Text(
                              item,
                              style: const TextStyle(
                                  color: Color(0xFFE2E8F0), fontSize: 13),
                            ),
                            trailing: IconButton(
                              icon: const Icon(Icons.delete_outline,
                                  color: Color(0xFFF87171), size: 18),
                              onPressed: () {
                                _commands.removeAt(idx);
                                ChuanyueRemotePreferences.setQuickCommands(
                                    _commands);
                                setDialogState(() {});
                                setState(() {});
                              },
                            ),
                          );
                        },
                      ),
                    ),
                  ],
                ),
              ),
              actions: [
                TextButton(
                  onPressed: () {
                    final defaults =
                        ChuanyueRemotePreferences.resetQuickCommands();
                    setDialogState(() => _commands = defaults);
                    setState(() => _commands = defaults);
                  },
                  child: const Text('恢复默认'),
                ),
                ElevatedButton(
                  onPressed: () => Navigator.of(dCtx).pop(),
                  child: const Text('完成'),
                ),
              ],
            );
          },
        );
      },
    );
    addCtrl.dispose();
  }

  void _fillCommand(String cmd) {
    _controller.text = cmd;
    _controller.selection = TextSelection.fromPosition(
      TextPosition(offset: _controller.text.length),
    );
    _focusNode.requestFocus();
  }

  Widget _miniChip(String label, VoidCallback onTap) {
    return ActionChip(
      backgroundColor: const Color(0xFF252C3B),
      side: const BorderSide(color: Color(0xFF394256), width: 0.7),
      visualDensity: VisualDensity.compact,
      label: Text(
        label,
        style: const TextStyle(color: Color(0xFFE2E8F0), fontSize: 11.5),
      ),
      onPressed: onTap,
    );
  }

  @override
  Widget build(BuildContext context) {
    final bottomInset = MediaQuery.of(context).viewInsets.bottom;
    return Padding(
      padding: EdgeInsets.only(bottom: bottomInset),
      child: SafeArea(
        top: false,
        child: Container(
          decoration: const BoxDecoration(
            color: Color(0xFF171B24),
            borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
            border: Border(
              top: BorderSide(color: Color(0x28FFFFFF), width: 0.8),
            ),
          ),
          padding: const EdgeInsets.fromLTRB(16, 10, 16, 14),
          child: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Center(
                  child: Container(
                    width: 38,
                    height: 4,
                    margin: const EdgeInsets.only(bottom: 10),
                    decoration: BoxDecoration(
                      color: const Color(0xFF475569),
                      borderRadius: BorderRadius.circular(2),
                    ),
                  ),
                ),
                Row(
                  children: [
                    const Icon(Icons.auto_awesome_rounded,
                        size: 18, color: Color(0xFF60A5FA)),
                    const SizedBox(width: 6),
                    const Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            '快捷指令与语音输入',
                            style: TextStyle(
                              color: Colors.white,
                              fontSize: 15,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          Text(
                            '点输入法话筒可直接语音转文字（零额外权限）',
                            style: TextStyle(
                              color: Color(0xFF94A3B8),
                              fontSize: 11,
                            ),
                          ),
                        ],
                      ),
                    ),
                    TextButton.icon(
                      onPressed: _openManageCommands,
                      icon: const Icon(Icons.edit_note_rounded, size: 17),
                      label: const Text('管理指令', style: TextStyle(fontSize: 12)),
                      style: TextButton.styleFrom(
                        foregroundColor: const Color(0xFF93C5FD),
                        padding: const EdgeInsets.symmetric(horizontal: 6),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 10),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: _commands.map((cmd) {
                    return GestureDetector(
                      onLongPress: () {
                        setState(() {
                          _commands.remove(cmd);
                          ChuanyueRemotePreferences.setQuickCommands(_commands);
                        });
                        showToast('已删除指令：$cmd');
                      },
                      child: ActionChip(
                        backgroundColor: const Color(0xFF232B3B),
                        side: const BorderSide(
                            color: Color(0xFF334155), width: 0.8),
                        visualDensity: VisualDensity.compact,
                        label: Text(
                          cmd,
                          style: const TextStyle(
                            color: Color(0xFFE2E8F0),
                            fontSize: 12,
                          ),
                        ),
                        onPressed: () => _fillCommand(cmd),
                      ),
                    );
                  }).toList(),
                ),
                const SizedBox(height: 10),
                TextField(
                  controller: _controller,
                  focusNode: _focusNode,
                  autofocus: true,
                  minLines: 2,
                  maxLines: 4,
                  textInputAction: TextInputAction.newline,
                  style: const TextStyle(color: Colors.white, fontSize: 14),
                  decoration: InputDecoration(
                    hintText: '在此输入要发给电脑的文字或 AI 指令…\n点击上方快捷芯片可一键填入修改',
                    hintStyle: const TextStyle(
                        color: Color(0xFF64748B), fontSize: 12.5),
                    filled: true,
                    fillColor: const Color(0xFF0F131B),
                    contentPadding: const EdgeInsets.all(12),
                    border: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide:
                          const BorderSide(color: Color(0xFF334155), width: 0.8),
                    ),
                    enabledBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide:
                          const BorderSide(color: Color(0xFF334155), width: 0.8),
                    ),
                    focusedBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide:
                          const BorderSide(color: Color(0xFF3B82F6), width: 1.2),
                    ),
                  ),
                ),
                const SizedBox(height: 10),
                Row(
                  children: [
                    Expanded(
                      child: OutlinedButton.icon(
                        onPressed: _sending
                            ? null
                            : () => _sendText(pressEnter: false),
                        icon: const Icon(Icons.send_outlined, size: 16),
                        label: const Text('发送文字'),
                        style: OutlinedButton.styleFrom(
                          foregroundColor: Colors.white,
                          side: const BorderSide(color: Color(0xFF475569)),
                          padding: const EdgeInsets.symmetric(vertical: 11),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 10),
                    Expanded(
                      child: ElevatedButton.icon(
                        onPressed: _sending
                            ? null
                            : () => _sendText(pressEnter: true),
                        icon: const Icon(Icons.keyboard_return_rounded,
                            size: 16),
                        label: const Text('发送并回车'),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: const Color(0xFF2563EB),
                          foregroundColor: Colors.white,
                          padding: const EdgeInsets.symmetric(vertical: 11),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 8),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: [
                    _miniChip('仅发回车', () => widget.onInputKey('VK_RETURN')),
                    _miniChip('Ctrl+V 粘贴',
                        () => widget.onSendCombo('VK_V', ctrl: true)),
                    _miniChip('Ctrl+C 中断',
                        () => widget.onSendCombo('VK_C', ctrl: true)),
                    _miniChip('Esc', () => widget.onInputKey('VK_ESCAPE')),
                  ],
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
"""
    text_sender_path = src / "flutter/lib/mobile/widgets/chuanyue_text_sender.dart"
    text_sender_path.parent.mkdir(parents=True, exist_ok=True)
    if not text_sender_path.exists() or (
        "_kCyTypoHints" not in text_sender_path.read_text(encoding="utf-8")
        and text_sender_path.read_text(encoding="utf-8") != mobile_text_sender
    ):
        text_sender_path.write_text(mobile_text_sender, encoding="utf-8")
        changed.append("flutter/lib/mobile/widgets/chuanyue_text_sender.dart")

    mobile_ui = r"""import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/consts.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/platform_model.dart';
import 'package:get/get.dart';

import 'chuanyue_remote_preferences.dart';

class ChuanyuePortraitBottomBar extends StatelessWidget {
  final FFI ffi;
  final bool touchpadVisible;
  final VoidCallback onOpenTextSender;
  final VoidCallback onToggleTouchpad;
  final VoidCallback onShowDesktop;
  final VoidCallback onOpenKeyboard;
  final VoidCallback onOpenDrawer;

  const ChuanyuePortraitBottomBar({
    Key? key,
    required this.ffi,
    required this.touchpadVisible,
    required this.onOpenTextSender,
    required this.onToggleTouchpad,
    required this.onShowDesktop,
    required this.onOpenKeyboard,
    required this.onOpenDrawer,
  }) : super(key: key);

  @override
  Widget build(BuildContext context) {
    final canInput = !isWebDesktop && !ffi.ffiModel.viewOnly && ffi.ffiModel.keyboard;
    return Container(
      decoration: const BoxDecoration(
        color: Color(0xEA0D1017),
        border: Border(top: BorderSide(color: Color(0x1FFFFFFF), width: 0.6)),
      ),
      child: SafeArea(
        top: false,
        child: SizedBox(
          height: 58,
          child: Row(
            children: [
              if (canInput)
                Expanded(
                  child: _item(
                    icon: Icons.auto_awesome_rounded,
                    label: '指令',
                    color: const Color(0xFF93C5FD),
                    onTap: onOpenTextSender,
                  ),
                ),
              if (!ffi.ffiModel.isPeerAndroid && canInput)
                Expanded(
                  child: _item(
                    icon: Icons.mouse_outlined,
                    label: '触控板',
                    active: touchpadVisible,
                    onTap: onToggleTouchpad,
                  ),
                ),
              if (canInput)
                Expanded(
                  child: _item(
                    icon: Icons.keyboard_alt_outlined,
                    label: '键盘',
                    onTap: onOpenKeyboard,
                  ),
                ),
              if (!ffi.ffiModel.isPeerAndroid && canInput)
                Expanded(
                  child: _item(
                    icon: Icons.desktop_windows_outlined,
                    label: '桌面',
                    onTap: onShowDesktop,
                  ),
                ),
              Expanded(
                child: _item(
                  icon: Icons.tune_rounded,
                  label: '操作',
                  onTap: onOpenDrawer,
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _item({
    required IconData icon,
    required String label,
    required VoidCallback onTap,
    bool active = false,
    Color? color,
  }) {
    final fg = active ? const Color(0xFF60A5FA) : (color ?? Colors.white);
    return InkWell(
      onTap: onTap,
      child: Column(
        mainAxisAlignment: MainAxisAlignment.center,
        children: [
          Icon(icon, color: fg, size: 20),
          const SizedBox(height: 3),
          Text(
            label,
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: TextStyle(
              color: active ? const Color(0xFF60A5FA) : const Color(0xFFE2E8F0),
              fontSize: 10.5,
              fontWeight: active ? FontWeight.w600 : FontWeight.normal,
            ),
          ),
        ],
      ),
    );
  }
}

class ChuanyueLandscapeRightRail extends StatelessWidget {
  final FFI ffi;
  final bool expanded;
  final bool dockLeft;
  final bool landMouseVisible;
  final bool landTouchpadVisible;
  final VoidCallback onToggleExpand;
  final VoidCallback onRotateScreen;
  final VoidCallback onOpenDrawer;
  final VoidCallback onOpenTextSender;
  final VoidCallback onToggleLandMouse;
  final VoidCallback onToggleLandTouchpad;
  final VoidCallback onOpenKeyboard;
  final VoidCallback onShowDesktop;
  final VoidCallback onShowAllWindows;

  const ChuanyueLandscapeRightRail({
    Key? key,
    required this.ffi,
    required this.expanded,
    required this.dockLeft,
    required this.landMouseVisible,
    required this.landTouchpadVisible,
    required this.onToggleExpand,
    required this.onRotateScreen,
    required this.onOpenDrawer,
    required this.onOpenTextSender,
    required this.onToggleLandMouse,
    required this.onToggleLandTouchpad,
    required this.onOpenKeyboard,
    required this.onShowDesktop,
    required this.onShowAllWindows,
  }) : super(key: key);

  @override
  Widget build(BuildContext context) {
    final vp = MediaQuery.of(context).viewPadding;
    final sideInset =
        math.max(dockLeft ? vp.left : vp.right, 18.0) + 10.0;
    final edgePad = dockLeft
        ? EdgeInsets.only(left: sideInset, top: 8, bottom: 8)
        : EdgeInsets.only(right: sideInset, top: 8, bottom: 8);

    if (!expanded) {
      return Align(
        alignment: dockLeft ? Alignment.topLeft : Alignment.topRight,
        child: Padding(
          padding: dockLeft
              ? EdgeInsets.only(top: 16, left: sideInset)
              : EdgeInsets.only(top: 16, right: sideInset),
          child: Material(
            color: Colors.transparent,
            child: InkWell(
              onTap: onToggleExpand,
              borderRadius: BorderRadius.circular(14),
              child: Container(
                width: 42,
                height: 42,
                decoration: BoxDecoration(
                  color: const Color(0xCC111622),
                  borderRadius: BorderRadius.circular(14),
                  border: Border.all(color: Colors.white30, width: 1.0),
                  boxShadow: const [
                    BoxShadow(
                      color: Color(0x44000000),
                      blurRadius: 8,
                      offset: Offset(0, 2),
                    ),
                  ],
                ),
                child: const Icon(Icons.tune_rounded,
                    color: Colors.white, size: 20),
              ),
            ),
          ),
        ),
      );
    }

    final canInput = !isWebDesktop && !ffi.ffiModel.viewOnly && ffi.ffiModel.keyboard;
    return Align(
      alignment: dockLeft ? Alignment.centerLeft : Alignment.centerRight,
      child: Padding(
        padding: edgePad,
        child: Material(
          color: Colors.transparent,
          child: Container(
            width: 62,
            decoration: BoxDecoration(
              color: const Color(0xE6101520),
              borderRadius: BorderRadius.circular(16),
              border: Border.all(color: Colors.white24, width: 0.9),
              boxShadow: const [
                BoxShadow(
                  color: Color(0x55000000),
                  blurRadius: 14,
                  offset: Offset(0, 4),
                ),
              ],
            ),
            child: SingleChildScrollView(
              padding: const EdgeInsets.symmetric(vertical: 6),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _railBtn(Icons.tune_rounded, '操作', onOpenDrawer),
                  if (canInput)
                    _railBtn(Icons.auto_awesome_rounded, '指令', onOpenTextSender,
                        color: const Color(0xFF93C5FD)),
                  if (!ffi.ffiModel.isPeerAndroid && canInput) ...[
                    _railBtn(
                      Icons.swap_vert_circle_outlined,
                      '鼠键',
                      onToggleLandMouse,
                      color: landMouseVisible
                          ? const Color(0xFF60A5FA)
                          : Colors.white70,
                    ),
                    _railBtn(
                      Icons.mouse_outlined,
                      '触控板',
                      onToggleLandTouchpad,
                      color: landTouchpadVisible
                          ? const Color(0xFF60A5FA)
                          : Colors.white70,
                    ),
                  ],
                  _railBtn(Icons.screen_rotation_rounded, '旋转', onRotateScreen,
                      color: Colors.lightBlueAccent),
                  if (canInput)
                    _railBtn(Icons.keyboard_alt_outlined, '键盘', onOpenKeyboard),
                  if (!ffi.ffiModel.isPeerAndroid && canInput) ...[
                    _railBtn(Icons.desktop_windows_outlined, '显示桌面', onShowDesktop),
                    _railBtn(Icons.view_carousel_outlined, '所有窗口', onShowAllWindows),
                  ],
                  const Divider(height: 8, color: Colors.white12),
                  InkWell(
                    onTap: onToggleExpand,
                    borderRadius: BorderRadius.circular(10),
                    child: Padding(
                      padding: const EdgeInsets.symmetric(
                          horizontal: 10, vertical: 6),
                      child: Column(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Icon(
                              dockLeft
                                  ? Icons.chevron_left_rounded
                                  : Icons.chevron_right_rounded,
                              color: Colors.white70,
                              size: 18),
                          const Text('收起',
                              style: TextStyle(
                                  color: Colors.white70, fontSize: 9.5)),
                        ],
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _railBtn(IconData icon, String label, VoidCallback onTap,
      {Color color = Colors.white}) {
    return InkWell(
      onTap: onTap,
      borderRadius: BorderRadius.circular(10),
      child: Container(
        width: 56,
        padding: const EdgeInsets.symmetric(vertical: 6, horizontal: 2),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(icon, size: 20, color: color),
            const SizedBox(height: 2),
            Text(
              label,
              textAlign: TextAlign.center,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: const TextStyle(color: Color(0xFFE2E8F0), fontSize: 10),
            ),
          ],
        ),
      ),
    );
  }
}

class ChuanyueCompactKeyboardBar extends StatelessWidget {
  final VoidCallback onHideKeyboard;
  final void Function(String keyName) onInputKey;
  final void Function(String keyName, {bool ctrl, bool alt, bool command})
      onSendCombo;

  const ChuanyueCompactKeyboardBar({
    Key? key,
    required this.onHideKeyboard,
    required this.onInputKey,
    required this.onSendCombo,
  }) : super(key: key);

  @override
  Widget build(BuildContext context) {
    Widget pill(String label, VoidCallback onTap, {bool primary = false}) {
      return Padding(
        padding: const EdgeInsets.symmetric(horizontal: 3, vertical: 4),
        child: Material(
          color: primary ? const Color(0xFF2563EB) : const Color(0xFF262D3B),
          borderRadius: BorderRadius.circular(7),
          child: InkWell(
            borderRadius: BorderRadius.circular(7),
            onTap: onTap,
            child: Padding(
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 5),
              child: Text(
                label,
                style: const TextStyle(
                  color: Colors.white,
                  fontSize: 12,
                  fontWeight: FontWeight.w500,
                ),
              ),
            ),
          ),
        ),
      );
    }

    return Container(
      height: 38,
      color: const Color(0xDF0F141E),
      padding: const EdgeInsets.symmetric(horizontal: 6),
      child: ListView(
        scrollDirection: Axis.horizontal,
        children: [
          pill('收起', onHideKeyboard, primary: true),
          pill('Esc', () => onInputKey('VK_ESCAPE')),
          pill('退格', () => onInputKey('VK_BACK')),
          pill('回车', () => onInputKey('VK_RETURN')),
          pill('Ctrl+C', () => onSendCombo('VK_C', ctrl: true)),
          pill('Ctrl+V', () => onSendCombo('VK_V', ctrl: true)),
          pill('Ctrl+A', () => onSendCombo('VK_A', ctrl: true)),
          pill('Tab', () => onInputKey('VK_TAB')),
        ],
      ),
    );
  }
}

void showChuanyueActionSheet({
  required BuildContext context,
  required FFI ffi,
  required SessionID sessionId,
  required String peerId,
  required bool dockLeft,
  required ValueChanged<bool> onDockSideChanged,
  required double touchpadSpeed,
  required ValueChanged<double> onTouchpadSpeedChanged,
  required VoidCallback onOpenTextSender,
  required VoidCallback onDisconnect,
  required VoidCallback onRotateScreen,
  required VoidCallback onResetView,
  required VoidCallback onOpenOptions,
  required VoidCallback onOpenMoreActions,
  required VoidCallback onShowGestureHelp,
  required void Function(String keyName,
          {bool ctrl, bool alt, bool command})
      onSendCombo,
  required void Function(String keyName) onInputKey,
}) {
  final isMuted =
      bind.sessionGetToggleOptionSync(sessionId: sessionId, arg: 'disable-audio').obs;
  final isTouchRx = ffi.ffiModel.touchMode.obs;
  final dockLeftRx = dockLeft.obs;
  final speedRx = touchpadSpeed.obs;

  showModalBottomSheet<void>(
    context: context,
    isScrollControlled: true,
    backgroundColor: Colors.transparent,
    builder: (ctx) {
      Widget topTile({
        required IconData icon,
        required String label,
        required VoidCallback onTap,
        Color iconColor = Colors.white,
      }) {
        return Expanded(
          child: Material(
            color: const Color(0xFF2C313C),
            borderRadius: BorderRadius.circular(14),
            child: InkWell(
              borderRadius: BorderRadius.circular(14),
              onTap: onTap,
              child: Padding(
                padding: const EdgeInsets.symmetric(vertical: 14),
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Icon(icon, color: iconColor, size: 24),
                    const SizedBox(height: 6),
                    Text(label,
                        style: const TextStyle(
                            color: Colors.white, fontSize: 12)),
                  ],
                ),
              ),
            ),
          ),
        );
      }

      Widget segBtn({
        required String label,
        required bool active,
        required VoidCallback onTap,
      }) {
        return Expanded(
          child: GestureDetector(
            onTap: onTap,
            child: Container(
              alignment: Alignment.center,
              decoration: BoxDecoration(
                color: active ? const Color(0xFF2563EB) : Colors.transparent,
                borderRadius: BorderRadius.circular(9),
              ),
              child: Text(
                label,
                style: TextStyle(
                  color: active ? Colors.white : const Color(0xFFCBD5E1),
                  fontSize: 13,
                  fontWeight: active ? FontWeight.w600 : FontWeight.normal,
                ),
              ),
            ),
          ),
        );
      }

      Widget listTile({
        required IconData icon,
        required String title,
        required VoidCallback onTap,
        Color iconColor = const Color(0xFFCBD5E1),
      }) {
        return ListTile(
          dense: true,
          leading: Icon(icon, color: iconColor, size: 20),
          title: Text(title,
              style: const TextStyle(color: Colors.white, fontSize: 14)),
          trailing: const Icon(Icons.chevron_right,
              color: Color(0xFF64748B), size: 18),
          onTap: () {
            Navigator.of(ctx).pop();
            onTap();
          },
        );
      }

      Widget quickKey(String label, VoidCallback onTap) {
        return ActionChip(
          backgroundColor: const Color(0xFF2C313C),
          side: const BorderSide(color: Color(0xFF3E4554)),
          label: Text(label,
              style: const TextStyle(color: Colors.white, fontSize: 12)),
          onPressed: () {
            Navigator.of(ctx).pop();
            onTap();
          },
        );
      }

      return SafeArea(
        top: false,
        child: Container(
          constraints: BoxConstraints(
            maxHeight: MediaQuery.of(ctx).size.height * 0.86,
          ),
          decoration: const BoxDecoration(
            color: Color(0xFF191D24),
            borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
          ),
          child: SingleChildScrollView(
            padding: const EdgeInsets.fromLTRB(16, 10, 16, 20),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Center(
                  child: Container(
                    width: 38,
                    height: 4,
                    margin: const EdgeInsets.only(bottom: 14),
                    decoration: BoxDecoration(
                      color: const Color(0xFF475569),
                      borderRadius: BorderRadius.circular(2),
                    ),
                  ),
                ),
                // Top 4-grid tiles (matching UU 远程)
                Row(
                  children: [
                    topTile(
                      icon: Icons.logout_rounded,
                      label: '退出远控',
                      iconColor: const Color(0xFFF87171),
                      onTap: () {
                        Navigator.of(ctx).pop();
                        onDisconnect();
                      },
                    ),
                    const SizedBox(width: 10),
                    topTile(
                      icon: Icons.screen_rotation_rounded,
                      label: '旋转屏幕',
                      iconColor: const Color(0xFF60A5FA),
                      onTap: () {
                        Navigator.of(ctx).pop();
                        onRotateScreen();
                      },
                    ),
                    const SizedBox(width: 10),
                    Obx(() => topTile(
                          icon: isMuted.value
                              ? Icons.volume_off_rounded
                              : Icons.volume_up_rounded,
                          label: isMuted.value ? '已静音' : '声音',
                          onTap: () {
                            bind.sessionToggleOption(
                                sessionId: sessionId, value: 'disable-audio');
                            isMuted.value = !isMuted.value;
                          },
                        )),
                    const SizedBox(width: 10),
                    topTile(
                      icon: Icons.fit_screen_rounded,
                      label: '画面复位',
                      onTap: () {
                        Navigator.of(ctx).pop();
                        onResetView();
                      },
                    ),
                  ],
                ),
                if (!ffi.ffiModel.isPeerAndroid) ...[
                  const SizedBox(height: 14),
                  const Text('操控模式（按设备自动记忆）',
                      style:
                          TextStyle(color: Color(0xFF94A3B8), fontSize: 12)),
                  const SizedBox(height: 6),
                  Obx(() {
                    final isTouch = isTouchRx.value;
                    return Container(
                      height: 42,
                      padding: const EdgeInsets.all(4),
                      decoration: BoxDecoration(
                        color: const Color(0xFF2C313C),
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: Row(
                        children: [
                          segBtn(
                            label: '屏幕触控',
                            active: isTouch,
                            onTap: () {
                              if (!isTouch) {
                                ffi.ffiModel.toggleTouchMode();
                                isTouchRx.value = ffi.ffiModel.touchMode;
                                bind.mainSetLocalOption(
                                    key: kOptionTouchMode, value: 'Y');
                                ChuanyueRemotePreferences.setTouchMode(
                                    peerId, true);
                              }
                            },
                          ),
                          segBtn(
                            label: '鼠标指针',
                            active: !isTouch,
                            onTap: () {
                              if (isTouch) {
                                ffi.ffiModel.toggleTouchMode();
                                isTouchRx.value = ffi.ffiModel.touchMode;
                                bind.mainSetLocalOption(
                                    key: kOptionTouchMode, value: 'N');
                                ChuanyueRemotePreferences.setTouchMode(
                                    peerId, false);
                              }
                            },
                          ),
                        ],
                      ),
                    );
                  }),
                  const SizedBox(height: 12),
                  const Text('横屏工具栏停靠',
                      style:
                          TextStyle(color: Color(0xFF94A3B8), fontSize: 12)),
                  const SizedBox(height: 6),
                  Obx(() {
                    final left = dockLeftRx.value;
                    return Container(
                      height: 40,
                      padding: const EdgeInsets.all(4),
                      decoration: BoxDecoration(
                        color: const Color(0xFF2C313C),
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: Row(
                        children: [
                          segBtn(
                            label: '停靠右侧',
                            active: !left,
                            onTap: () {
                              dockLeftRx.value = false;
                              onDockSideChanged(false);
                            },
                          ),
                          segBtn(
                            label: '停靠左侧（左手）',
                            active: left,
                            onTap: () {
                              dockLeftRx.value = true;
                              onDockSideChanged(true);
                            },
                          ),
                        ],
                      ),
                    );
                  }),
                  const SizedBox(height: 12),
                  const Text('触控板灵敏度',
                      style:
                          TextStyle(color: Color(0xFF94A3B8), fontSize: 12)),
                  const SizedBox(height: 6),
                  Obx(() {
                    final sp = speedRx.value;
                    return Container(
                      height: 40,
                      padding: const EdgeInsets.all(4),
                      decoration: BoxDecoration(
                        color: const Color(0xFF2C313C),
                        borderRadius: BorderRadius.circular(12),
                      ),
                      child: Row(
                        children: [
                          segBtn(
                            label: '精细 0.8x',
                            active: sp <= 0.9,
                            onTap: () {
                              speedRx.value = 0.8;
                              onTouchpadSpeedChanged(0.8);
                            },
                          ),
                          segBtn(
                            label: '标准 1.2x',
                            active: sp > 0.9 && sp < 1.6,
                            onTap: () {
                              speedRx.value = 1.2;
                              onTouchpadSpeedChanged(1.2);
                            },
                          ),
                          segBtn(
                            label: '快速 1.8x',
                            active: sp >= 1.6,
                            onTap: () {
                              speedRx.value = 1.8;
                              onTouchpadSpeedChanged(1.8);
                            },
                          ),
                        ],
                      ),
                    );
                  }),
                ],
                const SizedBox(height: 14),
                Container(
                  decoration: BoxDecoration(
                    color: const Color(0xFF252A34),
                    borderRadius: BorderRadius.circular(14),
                  ),
                  child: Column(
                    children: [
                      listTile(
                        icon: Icons.auto_awesome_rounded,
                        iconColor: const Color(0xFF60A5FA),
                        title: '快捷指令 / 语音发送',
                        onTap: onOpenTextSender,
                      ),
                      const Divider(height: 1, color: Color(0xFF333946)),
                      listTile(
                        icon: Icons.tv_rounded,
                        title: '显示与画质设置',
                        onTap: onOpenOptions,
                      ),
                      const Divider(height: 1, color: Color(0xFF333946)),
                      listTile(
                        icon: Icons.touch_app_rounded,
                        title: '手势操作说明',
                        onTap: onShowGestureHelp,
                      ),
                      const Divider(height: 1, color: Color(0xFF333946)),
                      listTile(
                        icon: Icons.apps_rounded,
                        title: '文件传输 / 音频 / 更多功能',
                        onTap: onOpenMoreActions,
                      ),
                    ],
                  ),
                ),
                const SizedBox(height: 14),
                const Text('系统快捷操作',
                    style:
                        TextStyle(color: Color(0xFF94A3B8), fontSize: 12.5)),
                const SizedBox(height: 8),
                Wrap(
                  spacing: 8,
                  runSpacing: 6,
                  children: [
                    quickKey('Esc', () => onInputKey('VK_ESCAPE')),
                    quickKey('Ctrl+Alt+Del',
                        () => bind.sessionCtrlAltDel(sessionId: sessionId)),
                    quickKey('复制/中断 Ctrl+C',
                        () => onSendCombo('VK_C', ctrl: true)),
                    quickKey('粘贴 Ctrl+V',
                        () => onSendCombo('VK_V', ctrl: true)),
                    quickKey('全选 Ctrl+A',
                        () => onSendCombo('VK_A', ctrl: true)),
                    quickKey('撤销 Ctrl+Z',
                        () => onSendCombo('VK_Z', ctrl: true)),
                    quickKey('切窗 Alt+Tab',
                        () => onSendCombo('VK_TAB', alt: true)),
                    quickKey('锁屏 Win+L',
                        () => onSendCombo('VK_L', command: true)),
                    quickKey('回车 Enter', () => onInputKey('VK_RETURN')),
                  ],
                ),
              ],
            ),
          ),
        ),
      );
    },
  );
}
"""
    mob_ui_path = src / "flutter/lib/mobile/widgets/chuanyue_mobile_remote_ui.dart"
    mob_ui_path.parent.mkdir(parents=True, exist_ok=True)
    if not mob_ui_path.exists() or (
        "showChuanyueDiagReportDialog" not in mob_ui_path.read_text(encoding="utf-8")
        and mob_ui_path.read_text(encoding="utf-8") != mobile_ui
    ):
        mob_ui_path.write_text(mobile_ui, encoding="utf-8")
        changed.append("flutter/lib/mobile/widgets/chuanyue_mobile_remote_ui.dart")

    # 6) 手机远控页接入：全屏 Stack + resizeToAvoidBottomInset:false + PopScope 返回确认 + 紧凑键盘条
    if "_cyFlushPendingShare" not in (src / "flutter/lib/mobile/pages/remote_page.dart").read_text(encoding="utf-8"):
        edit("flutter/lib/mobile/pages/remote_page.dart", [
        ("import '../widgets/custom_scale_widget.dart';",
         "import 'dart:math' as math;\nimport '../widgets/custom_scale_widget.dart';\nimport '../widgets/chuanyue_mobile_remote_ui.dart';\nimport '../widgets/chuanyue_remote_preferences.dart';\nimport '../widgets/chuanyue_text_sender.dart';\nimport '../widgets/chuanyue_touchpad.dart';"),
        ("SystemChrome.setEnabledSystemUIMode(SystemUiMode.manual, overlays: []);",
         "SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);"),
        ("""      _timer = Timer(kMobileDelaySoftKeyboardFocus, () {
        SystemChrome.setEnabledSystemUIMode(SystemUiMode.manual,
            overlays: SystemUiOverlay.values);
        _mobileFocusNode.requestFocus();
      });""",
         """      _timer = Timer(kMobileDelaySoftKeyboardFocus, () {
        SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);
        _mobileFocusNode.requestFocus();
      });"""),
        ("""                        : SafeArea(
                            child:
                                OrientationBuilder(builder: (ctx, orientation) {""",
         """                        : SafeArea(
                            top: false,
                            bottom: false,
                            left: false,
                            right: false,
                            child:
                                OrientationBuilder(builder: (ctx, orientation) {"""),
        ("  bool _showGestureHelp = false;",
         "  bool _showGestureHelp = false;\n  bool _cyRightRailExpanded = true;\n  bool _cyRailDockLeft = false;\n  bool _cyTouchpadVisible = true;\n  bool _cyLandMouseVisible = true;\n  bool _cyLandTouchpadVisible = false;\n  double _cyTouchpadSpeed = 1.2;\n  bool _cyPrefsLoaded = false;\n  bool _cyInitialFitDone = false;\n  bool _cyRetryingDirect = false;\n  bool? _cyForceLandscape;"),
        ("""  void onSoftKeyboardChanged(bool visible) {
    if (!visible) {""",
         """  void onSoftKeyboardChanged(bool visible) {
    if (!visible) {
      if (_showEdit && mounted) {
        _cyCloseKeyboard();
      }"""),
        ("""      if (mounted) {
        toolbarControls(context, widget.id, gFFI);""",
         """      if (mounted) {
        if (!_cyInitialFitDone) {
          _cyInitialFitDone = true;
          WidgetsBinding.instance.addPostFrameCallback((_) => _cyApplyAdaptiveFit());
        }
        toolbarControls(context, widget.id, gFFI);"""),
        ("""    await SystemChrome.setEnabledSystemUIMode(SystemUiMode.manual,
        overlays: SystemUiOverlay.values);""",
         """    await SystemChrome.setPreferredOrientations([]);
    await SystemChrome.setEnabledSystemUIMode(SystemUiMode.manual,
        overlays: SystemUiOverlay.values);"""),
        ("""    final showActionButton = !_showBar || keyboardIsVisible || _showGestureHelp;

    return WillPopScope(
      onWillPop: () async {
        clientClose(sessionId, gFFI);
        return false;
      },
      child: Scaffold(""",
         """    final showActionButton = _showGestureHelp;

    return PopScope(
      canPop: false,
      onPopInvoked: (didPop) async {
        if (didPop) return;
        await _cyHandleMobileBack();
      },
      child: Scaffold(
          resizeToAvoidBottomInset: false,"""),
        ("""            Obx(() {
              final chatKeyboardRequested =
                  gFFI.chatModel.softKeyboardRequested.value;
              return KeyHelpTools(
                  keyboardIsVisible: keyboardVisibilityController.isVisible &&
                      (_showEdit || chatKeyboardRequested),
                  showGestureHelp: _showGestureHelp);
            }),""",
         """            const SizedBox.shrink(),"""),
        ("""          bottomNavigationBar: Obx(() => Stack(
                alignment: Alignment.bottomCenter,
                children: [
                  gFFI.ffiModel.pi.isSet.isTrue &&
                          gFFI.ffiModel.waitForFirstImage.isTrue
                      ? emptyOverlay(MyTheme.canvasColor)
                      : () {
                          gFFI.ffiModel.tryShowAndroidActionsOverlay();
                          return Offstage();
                        }(),
                  _bottomWidget(),
                  gFFI.ffiModel.pi.isSet.isFalse
                      ? emptyOverlay(MyTheme.canvasColor)
                      : Offstage(),
                ],
              )),""",
         """          bottomNavigationBar: Obx(() {
            if (gFFI.ffiModel.pi.isSet.isTrue &&
                gFFI.ffiModel.waitForFirstImage.isFalse) {
              gFFI.ffiModel.tryShowAndroidActionsOverlay();
            }
            if (gFFI.ffiModel.pi.isSet.isFalse ||
                gFFI.ffiModel.waitForFirstImage.isTrue) {
              return emptyOverlay(MyTheme.canvasColor);
            }
            return _showGestureHelp ? getGestureHelp() : const SizedBox.shrink();
          }),"""),
        ("""                            OrientationBuilder(builder: (ctx, orientation) {
                              if (_currentOrientation != orientation) {
                                Timer(const Duration(milliseconds: 200), () {
                                  gFFI.dialogManager
                                      .resetMobileActionsOverlay(ffi: gFFI);
                                  _currentOrientation = orientation;
                                  gFFI.canvasModel.updateViewStyle();
                                });
                              }
                              return Container(
                                color: MyTheme.canvasColor,
                                child: inputModel.isPhysicalMouse.value
                                    ? getBodyForMobile()
                                    : RawTouchGestureDetectorRegion(
                                        child: getBodyForMobile(),
                                        ffi: gFFI,
                                      ),
                              );
                            }),""",
         """                            OrientationBuilder(builder: (ctx, orientation) {
                              if (_currentOrientation != orientation) {
                                _currentOrientation = orientation;
                                Timer(const Duration(milliseconds: 260), () {
                                  if (!mounted) return;
                                  gFFI.dialogManager
                                      .resetMobileActionsOverlay(ffi: gFFI);
                                  _cyApplyAdaptiveFit();
                                });
                                Timer(const Duration(milliseconds: 560), () {
                                  if (!mounted) return;
                                  _cyApplyAdaptiveFit();
                                });
                              }
                              final canvasChild = inputModel.isPhysicalMouse.value
                                  ? getBodyForMobile()
                                  : RawTouchGestureDetectorRegion(
                                      child: getBodyForMobile(),
                                      ffi: gFFI,
                                    );
                              final bottomInset =
                                  MediaQuery.of(context).viewInsets.bottom;
                              final keyboardActive =
                                  _showEdit || keyboardIsVisible;
                              final showControls = !keyboardActive &&
                                  !_showGestureHelp &&
                                  gFFI.ffiModel.pi.isSet.isTrue &&
                                  gFFI.ffiModel.waitForFirstImage.isFalse;
                              return Container(
                                color: MyTheme.canvasColor,
                                child: Stack(
                                  children: [
                                    Positioned.fill(child: canvasChild),
                                    if (showControls &&
                                        orientation == Orientation.portrait &&
                                        _cyTouchpadVisible &&
                                        !gFFI.ffiModel.isPeerAndroid)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        bottom: 58 +
                                            MediaQuery.of(context)
                                                .padding
                                                .bottom,
                                        child: ChuanyueVirtualTouchpad(
                                          ffi: gFFI,
                                          speed: _cyTouchpadSpeed,
                                          onSpeedChanged:
                                              _cySetTouchpadSpeed,
                                          onCollapse: () =>
                                              _cySetTouchpadVisible(false),
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.portrait)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        bottom: 0,
                                        child: ChuanyuePortraitBottomBar(
                                          ffi: gFFI,
                                          touchpadVisible: _cyTouchpadVisible,
                                          onOpenTextSender:
                                              _openChuanyueTextSender,
                                          onToggleTouchpad: () =>
                                              _cySetTouchpadVisible(
                                                  !_cyTouchpadVisible),
                                          onShowDesktop: () => _cySendCombo(
                                              'VK_D',
                                              command: true),
                                          onOpenKeyboard: openKeyboard,
                                          onOpenDrawer: _openChuanyueSheet,
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.landscape &&
                                        !gFFI.ffiModel.isPeerAndroid &&
                                        _cyLandTouchpadVisible)
                                      Positioned(
                                        left: _cyRailDockLeft
                                            ? null
                                            : math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .left,
                                                    12.0) +
                                                8.0,
                                        right: _cyRailDockLeft
                                            ? math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .right,
                                                    12.0) +
                                                8.0
                                            : null,
                                        bottom: math.max(
                                                MediaQuery.of(context)
                                                    .padding
                                                    .bottom,
                                                8.0) +
                                            6.0,
                                        child: ChuanyueVirtualTouchpad(
                                          ffi: gFFI,
                                          speed: _cyTouchpadSpeed,
                                          floating: true,
                                          onSpeedChanged: _cySetTouchpadSpeed,
                                          onCollapse: () =>
                                              _cySetLandTouchpadVisible(false),
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.landscape &&
                                        !gFFI.ffiModel.isPeerAndroid &&
                                        !_cyLandTouchpadVisible &&
                                        _cyLandMouseVisible)
                                      Positioned(
                                        left: _cyRailDockLeft
                                            ? null
                                            : math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .left,
                                                    14.0) +
                                                8.0,
                                        right: _cyRailDockLeft
                                            ? math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .right,
                                                    14.0) +
                                                8.0
                                            : null,
                                        top: (MediaQuery.of(context)
                                                    .size
                                                    .height -
                                                156.0) /
                                            2.0,
                                        child: ChuanyueLandscapeScrollStrip(
                                          ffi: gFFI,
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.landscape &&
                                        !gFFI.ffiModel.isPeerAndroid &&
                                        !_cyLandTouchpadVisible &&
                                        _cyLandMouseVisible)
                                      Positioned(
                                        left: _cyRailDockLeft
                                            ? null
                                            : math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .left,
                                                    14.0) +
                                                8.0,
                                        right: _cyRailDockLeft
                                            ? math.max(
                                                    MediaQuery.of(context)
                                                        .viewPadding
                                                        .right,
                                                    14.0) +
                                                8.0
                                            : null,
                                        bottom: math.max(
                                                MediaQuery.of(context)
                                                    .padding
                                                    .bottom,
                                                10.0) +
                                            4.0,
                                        child: ChuanyueLandscapeMouseCapsule(
                                          ffi: gFFI,
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.landscape)
                                      Positioned.fill(
                                        child: ChuanyueLandscapeRightRail(
                                          ffi: gFFI,
                                          expanded: _cyRightRailExpanded,
                                          dockLeft: _cyRailDockLeft,
                                          landMouseVisible: _cyLandMouseVisible,
                                          landTouchpadVisible:
                                              _cyLandTouchpadVisible,
                                          onToggleExpand: _cyToggleRightRail,
                                          onRotateScreen: () =>
                                              _cyToggleOrientation(orientation),
                                          onOpenDrawer: _openChuanyueSheet,
                                          onOpenTextSender:
                                              _openChuanyueTextSender,
                                          onToggleLandMouse: () =>
                                              _cySetLandMouseVisible(
                                                  !_cyLandMouseVisible),
                                          onToggleLandTouchpad: () =>
                                              _cySetLandTouchpadVisible(
                                                  !_cyLandTouchpadVisible),
                                          onOpenKeyboard: openKeyboard,
                                          onShowDesktop: () => _cySendCombo(
                                              'VK_D',
                                              command: true),
                                          onShowAllWindows: () => _cySendCombo(
                                              'VK_TAB',
                                              command: true),
                                        ),
                                      ),
                                    if (showControls &&
                                        !(keyboardActive && bottomInset <= 0))
                                      Positioned(
                                        top: MediaQuery.of(context)
                                                .padding
                                                .top +
                                            8,
                                        left: 10,
                                        child: Obx(() {
                                          final tag = ConnectionTypeState.tag(
                                              widget.id);
                                          if (!Get.isRegistered<ConnectionType>(
                                              tag: tag)) {
                                            return const SizedBox.shrink();
                                          }
                                          final ct =
                                              ConnectionTypeState.find(
                                                  widget.id);
                                          if (ct.direct.value ==
                                              kInvalidValueStr) {
                                            return const SizedBox.shrink();
                                          }
                                          final isDirect = ct.direct.value ==
                                              ConnectionType.strDirect;
                                          final st = ct.stream_type.value;
                                          final badgeText = isDirect
                                              ? (st.startsWith('WebRTC')
                                                  ? 'P2P·ICE'
                                                  : (st == 'UDP' || st == 'IPv6'
                                                      ? 'P2P·$st'
                                                      : '直连·${st.isEmpty ? 'TCP' : st}'))
                                              : (_cyRetryingDirect
                                                  ? '中继·重连中'
                                                  : '中继·重试直连');
                                          return Material(
                                            color: Colors.transparent,
                                            child: InkWell(
                                              onTap: (isDirect ||
                                                      _cyRetryingDirect)
                                                  ? null
                                                  : () async {
                                                      setState(() {
                                                        _cyRetryingDirect =
                                                            true;
                                                      });
                                                      try {
                                                        final status = await bind
                                                            .sessionPrepareRetryDirect(
                                                                sessionId:
                                                                    sessionId);
                                                        if (status == 'proxy') {
                                                          showToast(
                                                              '当前代理设置限制直连，请检查代理配置');
                                                          return;
                                                        }
                                                        if (status == 'ws') {
                                                          showToast(
                                                              '当前使用 WebSocket 传输，直连受限');
                                                          return;
                                                        }
                                                        if (status ==
                                                            'connecting') {
                                                          showToast(
                                                              '正在重连中，请稍候...');
                                                          return;
                                                        }
                                                        if (status ==
                                                            'not_found') {
                                                          showToast(
                                                              '当前会话已关闭，请重新连接');
                                                          return;
                                                        }
                                                        if (status ==
                                                            'ok_cleared') {
                                                          showToast(
                                                              '已解除强制中继锁定，正在重试直连...');
                                                        }
                                                        gFFI.ffiModel
                                                            .waitForFirstImage
                                                            .value = true;
                                                        gFFI.ffiModel.reconnect(
                                                            gFFI.dialogManager,
                                                            sessionId,
                                                            false);
                                                        Future.delayed(
                                                            const Duration(
                                                                seconds: 15),
                                                            () {
                                                          if (mounted &&
                                                              gFFI
                                                                  .ffiModel
                                                                  .waitForFirstImage
                                                                  .isTrue) {
                                                            showToast(
                                                                '直连重连耗时较长，可点击「取消」退出后重新进入');
                                                          }
                                                        });
                                                      } catch (e) {
                                                        showToast(
                                                            '重试直连失败：$e');
                                                      } finally {
                                                        Future.delayed(
                                                            const Duration(
                                                                milliseconds:
                                                                    800), () {
                                                          if (mounted) {
                                                            setState(() {
                                                              _cyRetryingDirect =
                                                                  false;
                                                            });
                                                          }
                                                        });
                                                      }
                                                    },
                                              borderRadius:
                                                  BorderRadius.circular(999),
                                              child: Container(
                                                padding:
                                                    const EdgeInsets.symmetric(
                                                        horizontal: 9,
                                                        vertical: 4),
                                                decoration: BoxDecoration(
                                                  color:
                                                      const Color(0xCC0F172A),
                                                  borderRadius:
                                                      BorderRadius.circular(
                                                          999),
                                                  border: Border.all(
                                                    color: isDirect
                                                        ? const Color(
                                                            0x8810B981)
                                                        : const Color(
                                                            0x88EF4444),
                                                  ),
                                                ),
                                                child: Row(
                                                  mainAxisSize:
                                                      MainAxisSize.min,
                                                  children: [
                                                    Container(
                                                      width: 7,
                                                      height: 7,
                                                      decoration: BoxDecoration(
                                                        color: isDirect
                                                            ? const Color(
                                                                0xFF10B981)
                                                            : const Color(
                                                                0xFFEF4444),
                                                        shape: BoxShape.circle,
                                                      ),
                                                    ),
                                                    const SizedBox(width: 5),
                                                    Text(
                                                      badgeText,
                                                      style: const TextStyle(
                                                        color: Colors.white,
                                                        fontSize: 11,
                                                        fontWeight:
                                                            FontWeight.w500,
                                                      ),
                                                    ),
                                                  ],
                                                ),
                                              ),
                                            ),
                                          );
                                        }),
                                      ),
                                    if (keyboardActive && bottomInset > 0)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        bottom: bottomInset,
                                        child: ChuanyueCompactKeyboardBar(
                                          onHideKeyboard: _cyCloseKeyboard,
                                          onInputKey: (k) =>
                                              inputModel.inputKey(k),
                                          onSendCombo: _cySendCombo,
                                        ),
                                      ),
                                    if (keyboardActive && bottomInset <= 0)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        top: 0,
                                        child: SafeArea(
                                          bottom: false,
                                          child: ChuanyueCompactKeyboardBar(
                                            onHideKeyboard: _cyCloseKeyboard,
                                            onInputKey: (k) =>
                                                inputModel.inputKey(k),
                                            onSendCombo: _cySendCombo,
                                          ),
                                        ),
                                      ),
                                  ],
                                ),
                              );
                            }),"""),
        ("""  // * Currently mobile does not enable map mode""",
         """  void _cyLoadPeerPreferences() {
    if (_cyPrefsLoaded || !mounted) return;
    _cyPrefsLoaded = true;
    final dockLeft = ChuanyueRemotePreferences.getRailDockLeft(widget.id);
    final padOpen = ChuanyueRemotePreferences.getTouchpadOpen(widget.id);
    final landMouseOpen = ChuanyueRemotePreferences.getLandMouseOpen(widget.id);
    final landPadOpen =
        ChuanyueRemotePreferences.getLandTouchpadOpen(widget.id);
    final padSpeed = ChuanyueRemotePreferences.getTouchpadSpeed(widget.id);
    final savedTouch = ChuanyueRemotePreferences.getTouchMode(widget.id);
    if (savedTouch != null && !gFFI.ffiModel.isPeerAndroid) {
      if (gFFI.ffiModel.touchMode != savedTouch) {
        gFFI.ffiModel.toggleTouchMode();
      }
    }
    setState(() {
      _cyRailDockLeft = dockLeft;
      _cyTouchpadVisible = padOpen;
      _cyLandMouseVisible = landMouseOpen;
      _cyLandTouchpadVisible = landPadOpen;
      _cyTouchpadSpeed = padSpeed;
    });
  }

  void _cySetLandMouseVisible(bool visible) {
    ChuanyueRemotePreferences.setLandMouseOpen(widget.id, visible);
    if (mounted) {
      setState(() {
        _cyLandMouseVisible = visible;
        if (visible) {
          _cyLandTouchpadVisible = false;
          ChuanyueRemotePreferences.setLandTouchpadOpen(widget.id, false);
        }
      });
    }
  }

  void _cySetLandTouchpadVisible(bool visible) {
    ChuanyueRemotePreferences.setLandTouchpadOpen(widget.id, visible);
    if (mounted) {
      setState(() => _cyLandTouchpadVisible = visible);
    }
  }

  void _cySetRailDockLeft(bool dockLeft) {
    ChuanyueRemotePreferences.setRailDockLeft(widget.id, dockLeft);
    if (mounted) {
      setState(() => _cyRailDockLeft = dockLeft);
    }
  }

  void _cySetTouchpadVisible(bool visible) {
    ChuanyueRemotePreferences.setTouchpadOpen(widget.id, visible);
    if (mounted) {
      setState(() => _cyTouchpadVisible = visible);
    }
  }

  void _cySetTouchpadSpeed(double speed) {
    ChuanyueRemotePreferences.setTouchpadSpeed(widget.id, speed);
    if (mounted) {
      setState(() => _cyTouchpadSpeed = speed);
    }
  }

  void _openChuanyueTextSender() {
    _cyCloseKeyboard();
    showChuanyueTextSenderSheet(
      context: context,
      ffi: gFFI,
      sessionId: sessionId,
      onInputKey: (k) => inputModel.inputKey(k),
      onSendCombo: _cySendCombo,
    );
  }

  Future<void> _cyApplyAdaptiveFit() async {
    if (!mounted) return;
    _cyLoadPeerPreferences();
    await bind.sessionSetViewStyle(
        sessionId: sessionId, value: kRemoteViewStyleAdaptive);
    await gFFI.canvasModel.updateViewStyle();
    gFFI.canvasModel.reset();
  }

  void _cyCloseKeyboard() {
    _timer?.cancel();
    if (_showEdit && mounted) {
      setState(() => _showEdit = false);
    }
    gFFI.invokeMethod("enable_soft_keyboard", false);
    _mobileFocusNode.unfocus();
    SystemChannels.textInput.invokeMethod('TextInput.hide');
    _physicalFocusNode.requestFocus();
  }

  Future<void> _cyDisconnectAndExit() async {
    _cyCloseKeyboard();
    await SystemChrome.setPreferredOrientations([]);
    closeConnection();
  }

  Future<void> _cyHandleMobileBack() async {
    if (_showEdit || keyboardVisibilityController.isVisible) {
      _cyCloseKeyboard();
      return;
    }
    if (_showGestureHelp && mounted) {
      setState(() => _showGestureHelp = false);
      return;
    }
    if (!mounted) return;
    final exit = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('退出远程控制'),
        content: const Text('确定断开当前连接并返回设备列表？'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('取消'),
          ),
          ElevatedButton(
            onPressed: () => Navigator.of(ctx).pop(true),
            child: const Text('断开并返回'),
          ),
        ],
      ),
    );
    if (exit == true) {
      await _cyDisconnectAndExit();
    }
  }

  Future<void> _cyToggleOrientation(Orientation current) async {
    final goLandscape = _cyForceLandscape != null
        ? !_cyForceLandscape!
        : (current == Orientation.portrait);
    _cyForceLandscape = goLandscape;
    if (goLandscape) {
      await SystemChrome.setPreferredOrientations([
        DeviceOrientation.landscapeLeft,
        DeviceOrientation.landscapeRight,
      ]);
    } else {
      await SystemChrome.setPreferredOrientations([
        DeviceOrientation.portraitUp,
      ]);
    }
    Timer(const Duration(milliseconds: 300), () {
      if (mounted) _cyApplyAdaptiveFit();
    });
    Timer(const Duration(milliseconds: 650), () {
      if (mounted) _cyApplyAdaptiveFit();
    });
  }

  void _cySendCombo(String keyName,
      {bool ctrl = false, bool alt = false, bool command = false}) {
    if (!gFFI.ffiModel.keyboard) return;
    bind.sessionInputKey(
      sessionId: sessionId,
      name: keyName,
      down: false,
      press: true,
      alt: alt,
      ctrl: ctrl,
      shift: false,
      command: command,
    );
  }

  void _cyToggleRightRail() {
    setState(() => _cyRightRailExpanded = !_cyRightRailExpanded);
  }

  void _openChuanyueSheet() {
    _cyCloseKeyboard();
    showChuanyueActionSheet(
      context: context,
      ffi: gFFI,
      sessionId: sessionId,
      peerId: widget.id,
      dockLeft: _cyRailDockLeft,
      onDockSideChanged: _cySetRailDockLeft,
      touchpadSpeed: _cyTouchpadSpeed,
      onTouchpadSpeedChanged: _cySetTouchpadSpeed,
      onOpenTextSender: _openChuanyueTextSender,
      onDisconnect: () => _cyDisconnectAndExit(),
      onRotateScreen: () =>
          _cyToggleOrientation(_currentOrientation ?? Orientation.portrait),
      onResetView: _cyApplyAdaptiveFit,
      onOpenOptions: () => showOptions(context, widget.id, gFFI.dialogManager),
      onOpenMoreActions: () => showActions(widget.id),
      onShowGestureHelp: () => setState(() => _showGestureHelp = true),
      onSendCombo: _cySendCombo,
      onInputKey: (k) => inputModel.inputKey(k),
    );
  }

  // * Currently mobile does not enable map mode"""),
        ], src)

    # 6.5) 手机端全屏沉浸式画布不再因 viewInsets.bottom 或状态栏/导航栏内边距缩放或下移
    edit("flutter/lib/models/model.dart", [
        ("""    if (isMobile) {
      // Account for horizontal safe area insets on both orientations.
      w = w - mediaData.padding.left - mediaData.padding.right;
      // Vertically, subtract the bottom keyboard inset (viewInsets.bottom) and any
      // bottom overlay (e.g. key-help tools) so the canvas is not covered.
      h = h -
          mediaData.viewInsets.bottom -
          (parent.target?.cursorModel.keyHelpToolsRectToAdjustCanvas?.bottom ??
              0);
      // Orientation-specific handling:
      //  - Portrait: additionally subtract top padding (e.g. status bar / notch)
      //  - Landscape: does not subtract mediaData.padding.top/bottom (home indicator auto-hides)
      final isPortrait = size.height > size.width;
      if (isPortrait) {
        // In portrait mode, subtract the top safe-area padding (e.g. status bar / notch)
        // so the remote image is not truncated, while keeping the bottom inset to avoid
        // introducing unnecessary blank space around the canvas.
        //
        // iOS -> Android, portrait, adjust mode:
        // h = h (no padding subtracted): top and bottom are truncated
        //   https://github.com/user-attachments/assets/30ed4559-c27e-432b-847f-8fec23c9f998
        // h = h - top - bottom: extra blank spaces appear
        //   https://github.com/user-attachments/assets/12a98817-3b4e-43aa-be0f-4b03cf364b7e
        // h = h - top (current): works fine
        //   https://github.com/user-attachments/assets/95f047f2-7f47-4a36-8113-5023989a0c81
        h = h - mediaData.padding.top;
      }
    }""",
         """    if (isMobile) {
      // chuanyue v15: full-screen immersive canvas (resizeToAvoidBottomInset:false, no canvas SafeArea).
      // Do not subtract viewInsets.bottom or system bar padding so opening IME never shifts or rescales the canvas.
    }"""),
    ], src)

    # 7) 放行 Android 系统返回键（避免 RawKeyFocusScope 吞掉 LogicalKeyboardKey.goBack）
    edit("flutter/lib/common/widgets/remote_input.dart", [
        ("""            onKeyEvent: useRawKeyEvents
                ? null
                : (FocusNode node, KeyEvent event) =>
                    inputModel.handleKeyEvent(event),""",
         """            onKeyEvent: useRawKeyEvents
                ? null
                : (FocusNode node, KeyEvent event) {
                    if (isAndroid &&
                        (event.logicalKey == LogicalKeyboardKey.goBack ||
                            event.logicalKey == LogicalKeyboardKey.browserBack)) {
                      return KeyEventResult.ignored;
                    }
                    return inputModel.handleKeyEvent(event);
                  },"""),
    ], src)


# ---------------- v10 极简流畅核心补丁（原生 UDP/IPv6 打洞 + VP8 多线程 30fps） ----------------
def apply_v10_performance_clean(src: Path):
    # 1) 修复自建服默认关闭 UDP/IPv6 打洞的问题（src/common.rs:1357-1365）
    # 当未手动设置时，允许原生 UDP / IPv6 P2P 打洞；WebRTC 保持默认不开启以免握手异常
    edit("src/common.rs", [
        ("""    if key == keys::OPTION_ENABLE_UDP_PUNCH
        || key == keys::OPTION_ENABLE_IPV6_PUNCH
        || key == keys::OPTION_ENABLE_WEBRTC
    {
        if v.is_empty() {
            if !is_public(&Config::get_rendezvous_server()) {
                return "N".to_owned();
            }
        }
    }""",
         """    if key == keys::OPTION_ENABLE_UDP_PUNCH
        || key == keys::OPTION_ENABLE_IPV6_PUNCH
        || key == keys::OPTION_ENABLE_WEBRTC
    {
        if v.is_empty() {
            return "Y".to_owned();
        }
    }"""),
    ], src)

    # 2) v21: 保持上游默认仅在显式 direct-server=Y 时监听 21118（杜绝非安全连接红盾弹窗）

    # 3) VP8 软编在 Windows 上启用多线程并适度下调主动丢帧阈值（libs/scrap/src/common/vpxcodec.rs）
    edit("libs/scrap/src/common/vpxcodec.rs", [
        ("""                c.rc_dropframe_thresh = 25;
                c.g_threads = codec_thread_num(64) as _;""",
         """                c.rc_dropframe_thresh = 0;
                #[cfg(windows)]
                {
                    let auto_t = codec_thread_num(64);
                    let cpus = std::thread::available_parallelism()
                        .map(|n| n.get())
                        .unwrap_or(2);
                    let target = if cpus >= 8 {
                        auto_t.max(6)
                    } else if cpus >= 4 {
                        auto_t.max(2)
                    } else {
                        auto_t
                    };
                    c.g_threads = target.min(8) as _;
                }
                #[cfg(not(windows))]
                {
                    c.g_threads = codec_thread_num(64) as _;
                }"""),
    ], src)


# ---------------- v11 参考 PiuLink 核心流畅引擎补丁 ----------------
def apply_v11_piulink_engine(src: Path):
    """川岳远程 v11：把 PiuLink 最核心的流畅引擎思路接入 RustDesk 1.5.3：
    1. 参考 PiuLink media_udp.rs：直连 UDP socket 申请 4MB 收发缓冲（2MB/1MB 自动降级）防关键帧内核丢包
    2. 参考 PiuLink ultrafast+zerolatency：收紧 VBV 缓冲（400/500/600ms）、VP8 CPUUSED=14、
       开启多核并行 token 分区（TOKEN_PARTITIONS）、办公静态宏块跳过（STATIC_THRESHOLD=100）并打启动参数日志
    3. 消除控制端 fps_control() 误杀帧率：放宽降帧触发与折减比例，设保底帧率，避免 55s 内跌到 18fps
    4. 提升被控端 VideoQoS 启动帧率（24fps）与最低自动帧率（10fps）
    5. 一次性自动迁移旧版遗留 Low 画质与强制 vp8 锁定，确保现有设备升级即生效且不覆盖后续手动设置
    """
    # 1) 4MB UDP 媒体收发缓冲（libs/hbb_common/src/socket_client.rs，使用 socket2 0.3 API 与 udp.rs 一致）
    edit("libs/hbb_common/src/socket_client.rs", [
        ("""#[inline]
pub async fn new_direct_udp_for(target: &str) -> ResultType<(Arc<UdpSocket>, SocketAddr)> {
    let peer_addr = test_target(target).await?;
    let local_addr = Config::get_any_listen_addr(peer_addr.is_ipv4());
    let socket = UdpSocket::bind(local_addr).await?;
    Ok((Arc::new(socket), peer_addr))
}

/// `new_direct_udp_for` on the resolver's preferred address, with no handshake to prove it and a
/// second at most for the lookup: for the controller's NAT test, once per connection, where the
/// proof cost a round trip right before the connection it then opens to the same host.
#[inline]
pub async fn new_direct_udp_for_unverified(
    target: &str,
) -> ResultType<(Arc<UdpSocket>, SocketAddr)> {
    let peer_addr = super::timeout(1000, resolve_target(target)).await??;
    let local_addr = Config::get_any_listen_addr(peer_addr.is_ipv4());
    let socket = UdpSocket::bind(local_addr).await?;
    Ok((Arc::new(socket), peer_addr))
}""",
         """async fn bind_direct_udp_media(local_addr: SocketAddr) -> ResultType<UdpSocket> {
    let domain = if local_addr.is_ipv4() {
        socket2::Domain::ipv4()
    } else {
        socket2::Domain::ipv6()
    };
    if let Ok(sock) = socket2::Socket::new(domain, socket2::Type::dgram(), None) {
        if sock.set_nonblocking(true).is_ok() {
            for sz in [4 * 1024 * 1024usize, 2 * 1024 * 1024, 1024 * 1024] {
                if sock.set_recv_buffer_size(sz).is_ok() {
                    break;
                }
            }
            for sz in [4 * 1024 * 1024usize, 2 * 1024 * 1024, 1024 * 1024] {
                if sock.set_send_buffer_size(sz).is_ok() {
                    break;
                }
            }
            if sock.bind(&local_addr.into()).is_ok() {
                if let Ok(udp) = UdpSocket::from_std(sock.into_udp_socket()) {
                    return Ok(udp);
                }
            }
        }
    }
    Ok(UdpSocket::bind(local_addr).await?)
}

#[inline]
pub async fn new_direct_udp_for(target: &str) -> ResultType<(Arc<UdpSocket>, SocketAddr)> {
    let peer_addr = test_target(target).await?;
    let local_addr = Config::get_any_listen_addr(peer_addr.is_ipv4());
    let socket = bind_direct_udp_media(local_addr).await?;
    Ok((Arc::new(socket), peer_addr))
}

/// `new_direct_udp_for` on the resolver's preferred address, with no handshake to prove it and a
/// second at most for the lookup: for the controller's NAT test, once per connection, where the
/// proof cost a round trip right before the connection it then opens to the same host.
#[inline]
pub async fn new_direct_udp_for_unverified(
    target: &str,
) -> ResultType<(Arc<UdpSocket>, SocketAddr)> {
    let peer_addr = super::timeout(1000, resolve_target(target)).await??;
    let local_addr = Config::get_any_listen_addr(peer_addr.is_ipv4());
    let socket = bind_direct_udp_media(local_addr).await?;
    Ok((Arc::new(socket), peer_addr))
}"""),
    ], src)

    # 2) VP8 低延迟 VBV + 并行 token 分区 + CPUUSED=14 + 静态宏块阈值（libs/scrap/src/common/vpxcodec.rs）
    edit("libs/scrap/src/common/vpxcodec.rs", [
        ("""                c.rc_end_usage = vpx_rc_mode::VPX_CBR;""",
         """                c.rc_end_usage = vpx_rc_mode::VPX_CBR;
                // chuanyue v19: wider VBV buffer + zero dropframe to prevent GT1030/SW VP8 stutter on fast scroll
                c.rc_undershoot_pct = 85;
                c.rc_overshoot_pct = 100;
                c.rc_buf_initial_sz = 400;
                c.rc_buf_optimal_sz = 800;
                c.rc_buf_sz = 1200;"""),
        ("""                } else if config.codec == VpxVideoCodecId::VP8 {
                    // https://github.com/webmproject/libvpx/blob/972149cafeb71d6f08df89e91a0130d6a38c4b15/vpx/vp8cx.h#L172
                    // https://groups.google.com/a/webmproject.org/g/webm-discuss/c/DJhSrmfQ61M
                    call_vpx!(vpx_codec_control_(&mut ctx, VP8E_SET_CPUUSED as _, 12,));
                }""",
         """                } else if config.codec == VpxVideoCodecId::VP8 {
                    // chuanyue v13: faster realtime CPUUSED=14, multi-core token partitions & balanced static macroblock skip
                    call_vpx!(vpx_codec_control_(&mut ctx, VP8E_SET_CPUUSED as _, 14 as c_int,));
                    let token_parts: c_int = if c.g_threads >= 4 {
                        2
                    } else if c.g_threads >= 2 {
                        1
                    } else {
                        0
                    };
                    call_vpx!(vpx_codec_control_(
                        &mut ctx,
                        VP8E_SET_TOKEN_PARTITIONS as _,
                        token_parts,
                    ));
                    call_vpx!(vpx_codec_control_(
                        &mut ctx,
                        VP8E_SET_STATIC_THRESHOLD as _,
                        50 as c_uint,
                    ));
                    log::info!(
                        "[CY-PERF] VP8 encoder init: {}x{}, threads={}, token_parts={}, bitrate={}kbps",
                        config.width,
                        config.height,
                        c.g_threads,
                        token_parts,
                        c.rc_target_bitrate
                    );
                }"""),
    ], src)

    # 3) 消除控制端 fps_control() 误杀帧率（src/client/io_loop.rs）
    edit("src/client/io_loop.rs", [
        ("""        let mut limited_fps = if direct {
            min_decode_fps * 9 / 10 // 30 got 27
        } else {
            min_decode_fps * 4 / 5 // 30 got 24
        };""",
         """        let mut limited_fps = if direct {
            (min_decode_fps * 95 / 100).max(1)
        } else {
            (min_decode_fps * 9 / 10).max(1)
        };"""),
        ("""            if len > 1 && last_auto_fps > limited_fps || len > std::cmp::max(1, decode_fps / 2) {
                ctl.idle_counter = 0;
                return Some(false);
            }
            if len <= 1 {
                ctl.idle_counter += 1;
                if ctl.idle_counter > 3 && last_auto_fps + 3 <= limited_fps {
                    return Some(true);
                }
            }""",
         """            if len > 2 && last_auto_fps > limited_fps || len > std::cmp::max(3, decode_fps / 2) {
                ctl.idle_counter = 0;
                return Some(false);
            }
            if len <= 2 {
                ctl.idle_counter += 1;
                if ctl.idle_counter > 2 && last_auto_fps + 2 <= limited_fps {
                    return Some(true);
                }
            }"""),
        ("""            let mut auto_fps = limited_fps;
            if should_decrease && limited_fps < max_queue_len {
                auto_fps = limited_fps / 2;
            }
            if auto_fps < 1 {
                auto_fps = 1;
            }""",
         """            let mut auto_fps = limited_fps;
            if should_decrease && limited_fps < max_queue_len {
                auto_fps = (limited_fps * 3 / 4).max(1);
            }
            let floor_fps = std::cmp::min(custom_fps, std::cmp::min(min_decode_fps, 10));
            auto_fps = auto_fps.max(floor_fps).max(1);"""),
        ("let mut custom_fps = custom_fps.unwrap_or(30);",
         "let mut custom_fps = custom_fps.unwrap_or(60);"),
        ("""                self.handler
                    .set_connection_type(is_secured, direct, stream_type); // flutter -> connection_ready""",
         """                log::info!(
                    "[CY-CONN] peer={} transport={} direct={} secured={}",
                    self.handler.get_id(),
                    stream_type,
                    direct,
                    is_secured
                );
                self.handler
                    .set_connection_type(is_secured, direct, stream_type); // flutter -> connection_ready"""),
    ], src)

    # 4) v22: 解锁默认 60FPS，提升 VideoQoS 启动帧率（30fps）与最低自动帧率（10fps）
    edit("src/server/video_qos.rs", [
        ("pub const FPS: u32 = 30;",
         "pub const FPS: u32 = 60;"),
        ("pub const INIT_FPS: u32 = 15;\nconst MIN_AUTO_FPS: u32 = 5;",
         "pub const INIT_FPS: u32 = 30;\nconst MIN_AUTO_FPS: u32 = 10;"),
    ], src)

    # 5) 一次性迁移旧版遗留 Low 画质与强制 vp8 锁定（libs/hbb_common/src/config.rs）
    edit("libs/hbb_common/src/config.rs", [
        ("""                let mut config: PeerConfig = config;
                let mut store = false;""",
         """                let mut config: PeerConfig = config;
                let mut store = false;
                if config.options.get("chuanyue-v11-migrated").map(|s| s.as_str()) != Some("Y") {
                    if config.image_quality == "low" {
                        config.image_quality = "balanced".to_owned();
                    }
                    if config
                        .options
                        .get(keys::OPTION_CODEC_PREFERENCE)
                        .map(|s| s.as_str())
                        == Some("vp8")
                    {
                        config.options.remove(keys::OPTION_CODEC_PREFERENCE);
                    }
                    config
                        .options
                        .insert("chuanyue-v11-migrated".to_owned(), "Y".to_owned());
                    store = true;
                }
                if config.options.get("chuanyue-v22-fps60-migrated").map(|s| s.as_str()) != Some("Y") {
                    if matches!(
                        config.options.get(keys::OPTION_CUSTOM_FPS).map(|s| s.as_str()),
                        Some("20") | Some("24")
                    ) {
                        config
                            .options
                            .insert(keys::OPTION_CUSTOM_FPS.to_owned(), "60".to_owned());
                    }
                    config
                        .options
                        .insert("chuanyue-v22-fps60-migrated".to_owned(), "Y".to_owned());
                    store = true;
                }"""),
        ("""    pub fn load() -> UserDefaultConfig {
        Config::load_::<UserDefaultConfig>("_default")
    }""",
         """    pub fn load() -> UserDefaultConfig {
        static CHUANYUE_DEFAULT_MIGRATION_ONCE: std::sync::Once = std::sync::Once::new();
        CHUANYUE_DEFAULT_MIGRATION_ONCE.call_once(|| {
            let mut cfg = Config::load_::<UserDefaultConfig>("_default");
            let mut dirty = false;
            if cfg.options.get("chuanyue-v11-migrated").map(|s| s.as_str()) != Some("Y") {
                if cfg.options.get(keys::OPTION_IMAGE_QUALITY).map(|s| s.as_str()) == Some("low") {
                    cfg.options
                        .insert(keys::OPTION_IMAGE_QUALITY.to_owned(), "balanced".to_owned());
                }
                if cfg.options.get(keys::OPTION_CODEC_PREFERENCE).map(|s| s.as_str()) == Some("vp8") {
                    cfg.options.remove(keys::OPTION_CODEC_PREFERENCE);
                }
                cfg.options
                    .insert("chuanyue-v11-migrated".to_owned(), "Y".to_owned());
                dirty = true;
            }
            if cfg.options.get("chuanyue-v22-fps60-migrated").map(|s| s.as_str()) != Some("Y") {
                if matches!(
                    cfg.options.get(keys::OPTION_CUSTOM_FPS).map(|s| s.as_str()),
                    Some("20") | Some("24")
                ) {
                    cfg.options
                        .insert(keys::OPTION_CUSTOM_FPS.to_owned(), "60".to_owned());
                }
                cfg.options
                    .insert("chuanyue-v22-fps60-migrated".to_owned(), "Y".to_owned());
                dirty = true;
            }
            if dirty {
                cfg.store();
            }
        });
        Config::load_::<UserDefaultConfig>("_default")
    }"""),
    ], src)


# ---------------- v13 真直连双引擎（解除 TCP NAT 对 UDP 误判 + 国内 STUN WebRTC ICE + EasyTier 真 P2P 竞速 + 消除无效 encode fail 报错） ----------------
def apply_v13_direct_and_encoder(src: Path, host: str):
    # 1) 替换 DEFAULT_ICE_SERVERS 为国内可达 STUN 节点（优先自建 STUN，移除大陆不可达 google STUN）
    edit("libs/hbb_common/src/webrtc.rs", [
        ("""static DEFAULT_ICE_SERVERS: [&str; 4] = [
    "stun:stun.cloudflare.com:3478",
    "stun:stun.l.google.com:19302",
    "stun:stun.antisip.com:3478",
    "stun:stun.nextcloud.com:443",
];""",
         f"""static DEFAULT_ICE_SERVERS: [&str; 4] = [
    "stun:{rust_escape(host)}:3478",
    "stun:stun.hitv.com:3478",
    "stun:stun.chat.bilibili.com:3478",
    "stun:stun.cloudflare.com:3478",
];"""),
    ], src)

    # 2) src/rendezvous_mediator.rs：将 TCP NAT 与 UDP 打洞彻底解耦，防止 TCP SYMMETRIC 一票否决 UDP/KCP
    edit("src/rendezvous_mediator.rs", [
        ("""        let relay_v4 = ph.nat_type.enum_value() == Ok(NatType::SYMMETRIC)
            || Config::get_nat_type() == NatType::SYMMETRIC as i32
            || relay
            || (config::is_disable_tcp_listen() && ph.udp_port <= 0);
        let punch_udp = !relay_v4 && ph.udp_port > 0;
        let punch_tcp = !relay_v4 && ph.udp_port <= 0 && ph.webrtc_sdp_offer.is_empty();""",
         """        // chuanyue v13: decouple TCP NAT SYMMETRIC classification from UDP/KCP punch eligibility
        let tcp_sym = ph.nat_type.enum_value() == Ok(NatType::SYMMETRIC)
            || Config::get_nat_type() == NatType::SYMMETRIC as i32;
        let punch_udp = !relay && ph.udp_port > 0;
        let punch_tcp = !relay
            && !tcp_sym
            && ph.udp_port <= 0
            && ph.webrtc_sdp_offer.is_empty()
            && !config::is_disable_tcp_listen();
        let relay_v4 = relay || (!punch_udp && !punch_tcp);
        log::info!(
            "[CY-PUNCH] from={peer_addr} ph_nat={:?} local_nat={} udp_port={} webrtc={} punch_udp={} punch_tcp={} relay_v4={}",
            ph.nat_type.enum_value(),
            Config::get_nat_type(),
            ph.udp_port,
            !ph.webrtc_sdp_offer.is_empty(),
            punch_udp,
            punch_tcp,
            relay_v4
        );"""),
    ], src)

    # 3) src/server/video_service.rs：libvpx 码控主动丢帧 VpxNoOutput 不再记为 ERROR 刷屏 + v22 Windows 编码线程提权
    edit("src/server/video_service.rs", [
        ("""fn run(vs: VideoService) -> ResultType<()> {
    let mut _raii = Raii::new(vs.idx, vs.sp.name());""",
         """fn run(vs: VideoService) -> ResultType<()> {
    let mut _raii = Raii::new(vs.idx, vs.sp.name());
    #[cfg(windows)]
    struct WinVideoThreadBoostGuard {
        prev_prio: i32,
    }
    #[cfg(windows)]
    impl Drop for WinVideoThreadBoostGuard {
        fn drop(&mut self) {
            extern "system" {
                fn GetCurrentThread() -> *mut std::ffi::c_void;
                fn SetThreadPriority(h_thread: *mut std::ffi::c_void, n_priority: i32) -> i32;
            }
            unsafe {
                if self.prev_prio != i32::MIN {
                    SetThreadPriority(GetCurrentThread(), self.prev_prio);
                }
            }
        }
    }
    #[cfg(windows)]
    let _prio_guard = unsafe {
        extern "system" {
            fn GetCurrentThread() -> *mut std::ffi::c_void;
            fn GetThreadPriority(h_thread: *mut std::ffi::c_void) -> i32;
            fn SetThreadPriority(h_thread: *mut std::ffi::c_void, n_priority: i32) -> i32;
        }
        let cur = GetCurrentThread();
        let prev = GetThreadPriority(cur);
        let ok = SetThreadPriority(cur, 1);
        log::info!("[CY-PERF] video thread boost above_normal={}", ok != 0);
        WinVideoThreadBoostGuard {
            prev_prio: if prev == 0x7fffffff { i32::MIN } else { prev },
        }
    };"""),
        ("""        Err(e) => {
            vpx_no_output = e.is::<scrap::VpxNoOutput>();
            *encode_fail_counter += 1;
            // Encoding errors are not frequent except on Android
            if !cfg!(target_os = "android") {
                log::error!("encode fail: {e:?}, times: {}", *encode_fail_counter,);
            }""",
         """        Err(e) => {
            vpx_no_output = e.is::<scrap::VpxNoOutput>();
            if vpx_no_output {
                log::debug!("[CY-PERF] vpx rate-control frame drop (no output)");
            } else {
                *encode_fail_counter += 1;
                // Encoding errors are not frequent except on Android
                if !cfg!(target_os = "android") {
                    log::error!("encode fail: {e:?}, times: {}", *encode_fail_counter,);
                }
            }"""),
    ], src)

    # 4) v21: 已移除 EasyTier 21118 不加密直连竞速（全部走 RustDesk 原生绿盾端到端加密 P2P/中继；内部极速 RDP 独立使用）


# ---------------- 图标 ----------------
def load_icon(p):
    from PIL import Image
    im = Image.open(p).convert("RGBA")
    if im.size[0] != im.size[1]:
        s = max(im.size)
        bg = im.getpixel((2, 2))
        sq = Image.new("RGBA", (s, s), bg)
        sq.paste(im, ((s - im.size[0]) // 2, (s - im.size[1]) // 2))
        im = sq
    return im


def rs(im, n):
    from PIL import Image
    return im.resize((n, n), Image.LANCZOS)


def save_png(im, path, src, mode=None):
    p = src / path
    p.parent.mkdir(parents=True, exist_ok=True)
    (im.convert(mode) if mode else im).save(p, optimize=True)
    changed.append(path)


def save_ico(big, small, sizes, path, src, small_max=48):
    p = src / path
    p.parent.mkdir(parents=True, exist_ok=True)
    frames = [rs(small if n <= small_max else big, n) for n in sizes]
    frames[-1].save(p, format="ICO", sizes=[(n, n) for n in sizes], append_images=frames[:-1])
    changed.append(path)


def glyph_alpha(small, n, frac):
    """从简化图标抠出白色「川岳」做透明底白字（Android 自适应前景 / 通知栏小图标）。"""
    import numpy as np
    from PIL import Image
    a = np.asarray(small.convert("RGB")).astype(float)
    alpha = np.clip((a.min(axis=2) - 60) / (230 - 60), 0, 1)
    ys, xs = np.where(alpha > 0.05)
    g = Image.fromarray((alpha * 255).astype("uint8"), "L").crop(
        (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1)
    )
    box = int(n * frac)
    sc = box / max(g.size)
    g = g.resize((max(1, round(g.size[0] * sc)), max(1, round(g.size[1] * sc))), Image.LANCZOS)
    L = Image.new("L", (n, n), 0)
    L.paste(g, ((n - g.size[0]) // 2, (n - g.size[1]) // 2))
    out = Image.new("RGBA", (n, n), (255, 255, 255, 0))
    out.putalpha(L)
    return out


def circle(im):
    from PIL import Image, ImageDraw
    n = im.size[0]
    m = Image.new("L", (n * 4, n * 4), 0)
    ImageDraw.Draw(m).ellipse((0, 0, n * 4 - 1, n * 4 - 1), fill=255)
    out = im.copy()
    out.putalpha(m.resize((n, n), Image.LANCZOS))
    return out


def apply_icons(src, big, small):
    from PIL import Image
    bg = big.convert("RGB").getpixel((3, 3))
    # Windows / 通用
    save_png(rs(big, 1024), "res/icon.png", src)
    save_png(rs(small, 32), "res/32x32.png", src)
    save_png(rs(big, 64), "res/64x64.png", src)
    save_png(rs(big, 128), "res/128x128.png", src)
    save_png(rs(big, 256), "res/128x128@2x.png", src)
    save_ico(big, small, [16, 24, 32, 48, 64, 128, 256], "res/icon.ico", src)
    save_ico(big, small, [16, 20, 24, 32], "res/tray-icon.ico", src)
    save_ico(big, small, [16, 24, 32, 48, 64, 128, 256], "flutter/windows/runner/resources/app_icon.ico", src)
    # Flutter 程序内
    save_png(rs(small, 512), "flutter/assets/icon.png", src)
    save_ico(big, small, [16, 24, 32, 48, 64, 128, 256], "flutter/assets/icon.ico", src)
    buf = io.BytesIO()
    rs(small, 256).convert("RGB").save(buf, "PNG")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'viewBox="0 0 256 256" width="256" height="256"><image width="256" height="256" '
        f'xlink:href="data:image/png;base64,{base64.b64encode(buf.getvalue()).decode()}"/></svg>\n'
    )
    (src / "flutter/assets/icon.svg").write_text(svg, encoding="utf-8")
    changed.append("flutter/assets/icon.svg")

    # Android
    R = "flutter/android/app/src/main/res"
    dens = {"mdpi": 1, "hdpi": 1.5, "xhdpi": 2, "xxhdpi": 3, "xxxhdpi": 4}
    for d, k in dens.items():
        n = int(48 * k)
        legacy = small if n <= 96 else big
        save_png(rs(legacy, n), f"{R}/mipmap-{d}/ic_launcher.png", src)
        rnd = Image.new("RGBA", (n, n), tuple(bg[:3]) + (255,))
        rnd.alpha_composite(glyph_alpha(small, n, 0.66))
        save_png(circle(rnd), f"{R}/mipmap-{d}/ic_launcher_round.png", src)
        save_png(glyph_alpha(small, int(108 * k), 0.56), f"{R}/mipmap-{d}/ic_launcher_foreground.png", src)
        save_png(glyph_alpha(small, int(24 * k), 0.92).convert("LA"), f"{R}/mipmap-{d}/ic_stat_logo.png", src)

    p = src / f"{R}/values/ic_launcher_background.xml"
    t = p.read_text(encoding="utf-8")
    t2 = re.sub(
        r'(<color name="ic_launcher_background">)#[0-9a-fA-F]{6,8}(</color>)',
        r"\g<1>#%02X%02X%02X\g<2>" % bg[:3],
        t,
    )
    if t2 != t:
        p.write_text(t2, encoding="utf-8")
        changed.append(f"{R}/values/ic_launcher_background.xml")
    return bg


def _is_ipv4(val: str) -> bool:
    return bool(re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", val.strip()))


def apply_v14_domain_migration(src: Path, host: str, legacy_hosts=None):
    """v14/v16 域名与中继迁移：参数化清理历史域名与品牌默认 relay-server（由 Secrets 传入）。"""
    if not host:
        return
    h = rust_escape(host)
    legacy_list = []
    for item in (legacy_hosts or []):
        s = item.strip()
        if s and s not in legacy_list:
            legacy_list.append(s)

    legacy_domains = [d for d in legacy_list if d != host and not _is_ipv4(d)]
    relay_targets = []
    for item in [host] + legacy_list:
        ep = f"{item}:21117"
        if ep not in relay_targets:
            relay_targets.append(ep)

    domain_blocks = []
    for d in legacy_domains:
        de = rust_escape(d)
        domain_blocks.append(
            f"""        if config.rendezvous_server.contains("{de}") {{
            config.rendezvous_server = config.rendezvous_server.replace("{de}", "{h}");
            store = true;
        }}
        for (_, v) in config.options.iter_mut() {{
            if v.contains("{de}") {{
                *v = v.replace("{de}", "{h}");
                store = true;
            }}
        }}"""
        )
    domain_code = "\n".join(domain_blocks)
    relay_cond = " || ".join(f'rv == "{rust_escape(ep)}"' for ep in relay_targets)
    relay_block = f"""        // chuanyue v16: one-time clear legacy hardcoded brand relay-server so clients follow hbbs -r
        if config.options.get("chuanyue-v16-relay-migrated").map(|s| s.as_str()) != Some("Y") {{
            if let Some(rv) = config.options.get("relay-server").map(|s| s.trim().to_owned()) {{
                if {relay_cond} {{
                    config.options.remove("relay-server");
                    store = true;
                }}
            }}
            config
                .options
                .insert("chuanyue-v16-relay-migrated".to_owned(), "Y".to_owned());
            store = true;
        }}
        // chuanyue v21: one-time disable legacy 21118 direct-server so all connections use native E2E encryption
        if config.options.get("chuanyue-v21-direct-secure-migrated").map(|s| s.as_str()) != Some("Y") {{
            if config.options.get("direct-server").map(|s| s.as_str()) == Some("Y") {{
                config.options.insert("direct-server".to_owned(), "N".to_owned());
            }}
            config
                .options
                .insert("chuanyue-v21-direct-secure-migrated".to_owned(), "Y".to_owned());
            store = true;
        }}"""
    extra = "\n".join(part for part in (domain_code, relay_block) if part)
    edit("libs/hbb_common/src/config.rs", [
        ("""    fn load() -> Config2 {
        let mut config = Config::load_::<Config2>("2");
        let mut store = false;""",
         f"""    fn load() -> Config2 {{
        let mut config = Config::load_::<Config2>("2");
        let mut store = false;
{extra}"""),
    ], src)


def apply_v16_reconnect_and_punch(src: Path):
    """v16：修复重连卡死、精准解除强制中继锁定、补齐主控端诊断日志与 UDP 等待下限保护。"""
    # 1) src/ui_session_interface.rs：保持普通 reconnect 语义，新增 prepare_retry_direct 显式解除强制中继
    edit("src/ui_session_interface.rs", [
        ("""                ConnectionState::Connecting => return,""",
         """                ConnectionState::Connecting => {
                    log::info!("[CY-RECONNECT] skipped reason=connecting");
                    return;
                }"""),
        ("""        let round = connection_round_state_lock.new_round();
        drop(connection_round_state_lock);""",
         """        let round = connection_round_state_lock.new_round();
        drop(connection_round_state_lock);
        log::info!("[CY-RECONNECT] accepted round={} force_relay={}", round, force_relay);"""),
        ("""    #[cfg(not(feature = "flutter"))]
    pub fn get_icon_path""",
         """    pub fn prepare_retry_direct(&self) -> String {
        if hbb_common::config::use_ws() {
            log::info!("[CY-RECONNECT] retry_direct blocked reason=ws");
            return "ws".to_owned();
        }
        if Config::is_proxy() {
            log::info!("[CY-RECONNECT] retry_direct blocked reason=proxy");
            return "proxy".to_owned();
        }
        {
            let state_lock = self.connection_round_state.lock().unwrap();
            if self.thread.lock().unwrap().is_some()
                && matches!(state_lock.state, ConnectionState::Connecting)
            {
                log::info!("[CY-RECONNECT] retry_direct blocked reason=connecting");
                return "connecting".to_owned();
            }
        }
        let mut lc = self.lc.write().unwrap();
        let mut cfg = lc.load_config();
        let had_saved = cfg.options.remove("force-always-relay").is_some();
        if had_saved {
            lc.save_config(cfg);
        }
        lc.peer_relay = false;
        lc.policy_relay = Config::is_proxy();
        lc.force_relay = lc.policy_relay || hbb_common::config::use_ws();
        log::info!(
            "[CY-RECONNECT] retry_direct prepared peer={} had_saved_relay={} policy_relay={} force_relay={}",
            lc.get_id(),
            had_saved,
            lc.policy_relay,
            lc.force_relay
        );
        if had_saved {
            "ok_cleared".to_owned()
        } else {
            "ok".to_owned()
        }
    }

    #[cfg(not(feature = "flutter"))]
    pub fn get_icon_path"""),
    ], src)

    # 2) src/flutter_ffi.rs：暴露 session_prepare_retry_direct 给 Flutter
    edit("src/flutter_ffi.rs", [
        ("""pub fn session_reconnect(session_id: SessionID, force_relay: bool) {
    if let Some(session) = sessions::get_session_by_session_id(&session_id) {
        session.reconnect(force_relay);
    }
    session_on_waiting_for_image_dialog_show(session_id);
}""",
         """pub fn session_reconnect(session_id: SessionID, force_relay: bool) {
    if let Some(session) = sessions::get_session_by_session_id(&session_id) {
        session.reconnect(force_relay);
    }
    session_on_waiting_for_image_dialog_show(session_id);
}

pub fn session_prepare_retry_direct(session_id: SessionID) -> String {
    if let Some(session) = sessions::get_session_by_session_id(&session_id) {
        return session.prepare_retry_direct();
    }
    "not_found".to_owned()
}

pub fn cy_seal_secret(plain: String) -> String {
    if plain.is_empty() {
        return String::new();
    }
    #[cfg(windows)]
    unsafe {
        use std::ptr::null_mut;
        #[repr(C)]
        struct DataBlob {
            cb_data: u32,
            pb_data: *mut u8,
        }
        #[link(name = "crypt32")]
        extern "system" {
            fn CryptProtectData(
                p_data_in: *const DataBlob,
                sz_data_descr: *const u16,
                p_optional_entropy: *const DataBlob,
                pv_reserved: *mut std::ffi::c_void,
                p_prompt_struct: *mut std::ffi::c_void,
                dw_flags: u32,
                p_data_out: *mut DataBlob,
            ) -> i32;
        }
        extern "system" {
            fn LocalFree(h_mem: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
        }
        let bytes = plain.as_bytes();
        let in_blob = DataBlob {
            cb_data: bytes.len() as u32,
            pb_data: bytes.as_ptr() as *mut u8,
        };
        let mut out_blob = DataBlob {
            cb_data: 0,
            pb_data: null_mut(),
        };
        if CryptProtectData(
            &in_blob,
            null_mut(),
            null_mut(),
            null_mut(),
            null_mut(),
            0x1,
            &mut out_blob,
        ) != 0
            && !out_blob.pb_data.is_null()
        {
            let slice = std::slice::from_raw_parts(out_blob.pb_data, out_blob.cb_data as usize);
            let mut hex = String::with_capacity(7 + slice.len() * 2);
            hex.push_str("dpapi1:");
            for b in slice {
                use std::fmt::Write;
                let _ = write!(&mut hex, "{:02x}", b);
            }
            LocalFree(out_blob.pb_data as *mut _);
            return hex;
        }
    }
    String::new()
}

pub fn cy_unseal_secret(sealed: String) -> String {
    #[cfg(windows)]
    if let Some(hex_str) = sealed.strip_prefix("dpapi1:") {
        if hex_str.len() % 2 == 0 && !hex_str.is_empty() {
            let mut raw = Vec::with_capacity(hex_str.len() / 2);
            let bytes = hex_str.as_bytes();
            let mut ok_hex = true;
            let mut i = 0;
            while i < bytes.len() {
                let s = std::str::from_utf8(&bytes[i..i + 2]).unwrap_or("");
                match u8::from_str_radix(s, 16) {
                    Ok(v) => raw.push(v),
                    Err(_) => {
                        ok_hex = false;
                        break;
                    }
                }
                i += 2;
            }
            if ok_hex && !raw.is_empty() {
                unsafe {
                    use std::ptr::null_mut;
                    #[repr(C)]
                    struct DataBlob {
                        cb_data: u32,
                        pb_data: *mut u8,
                    }
                    #[link(name = "crypt32")]
                    extern "system" {
                        fn CryptUnprotectData(
                            p_data_in: *const DataBlob,
                            ppsz_data_descr: *mut *mut u16,
                            p_optional_entropy: *const DataBlob,
                            pv_reserved: *mut std::ffi::c_void,
                            p_prompt_struct: *mut std::ffi::c_void,
                            dw_flags: u32,
                            p_data_out: *mut DataBlob,
                        ) -> i32;
                    }
                    extern "system" {
                        fn LocalFree(h_mem: *mut std::ffi::c_void) -> *mut std::ffi::c_void;
                    }
                    let in_blob = DataBlob {
                        cb_data: raw.len() as u32,
                        pb_data: raw.as_mut_ptr(),
                    };
                    let mut out_blob = DataBlob {
                        cb_data: 0,
                        pb_data: null_mut(),
                    };
                    if CryptUnprotectData(
                        &in_blob,
                        null_mut(),
                        null_mut(),
                        null_mut(),
                        null_mut(),
                        0x1,
                        &mut out_blob,
                    ) != 0
                        && !out_blob.pb_data.is_null()
                    {
                        let slice =
                            std::slice::from_raw_parts(out_blob.pb_data, out_blob.cb_data as usize);
                        let plain = String::from_utf8_lossy(slice).into_owned();
                        LocalFree(out_blob.pb_data as *mut _);
                        return plain;
                    }
                }
            }
        }
    }
    #[cfg(not(windows))]
    let _ = sealed;
    String::new()
}

pub fn cy_sha256_file(path: String) -> String {
    use sha2::{Digest, Sha256};
    use std::io::Read;
    let Ok(mut f) = std::fs::File::open(&path) else {
        return String::new();
    };
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        match f.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => hasher.update(&buf[..n]),
            Err(_) => return String::new(),
        }
    }
    hex::encode(hasher.finalize())
}"""),
    ], src)

    # 3) src/client.rs：udp_nat_wait 下限保护（200ms）+ 主控端策略诊断日志
    edit("src/client.rs", [
        ("""            let udp_nat_wait = if rtt < Self::TCP_RTT_PLAUSIBLE_MIN {
                Self::UDP_NAT_TEST_GRACE
            } else {
                rtt / 2
            };""",
         """            // chuanyue v19: floor udp_nat_wait at 280ms so mid-latency WAN links do not prematurely send udp_port=0
            let udp_nat_wait = if rtt < Self::TCP_RTT_PLAUSIBLE_MIN {
                Self::UDP_NAT_TEST_GRACE
            } else {
                (rtt / 2).max(Duration::from_millis(280))
            };"""),
        ("""        msg_out.set_punch_hole_request(PunchHoleRequest {""",
         """        log::info!(
            "[CY-POLICY] peer={} detected_nat={} reported_nat={:?} force_relay={} policy_relay={} proxy={} ws={} udp_port={} ipv6={} webrtc={} punch_type={}",
            peer,
            my_nat_type,
            nat_type,
            interface.is_force_relay(),
            interface.is_policy_relay(),
            Config::is_proxy(),
            use_ws(),
            udp_nat_port,
            ipv6.1.is_some(),
            !webrtc_sdp_offer.is_empty(),
            punch_type
        );
        msg_out.set_punch_hole_request(PunchHoleRequest {"""),
    ], src)


def apply_v17_fix_reconnect_deadlock(src: Path):
    """v17：根治 RustDesk 1.5.3 Windows 重连剪贴板 TokioMutex 死锁与旧循环阻塞退出。"""
    # 1) libs/clipboard/src/lib.rs：每次 get_rx_cliprdr_client 始终新建通道与独立 TokioMutex，彻底杜绝新旧 io_loop 互斥锁死锁
    edit("libs/clipboard/src/lib.rs", [
        ("""pub fn get_rx_cliprdr_client(
    peer_id: &str,
) -> (i32, Arc<TokioMutex<UnboundedReceiver<ClipboardFile>>>) {
    let mut lock = VEC_MSG_CHANNEL.write().unwrap();
    match lock.iter().find(|x| x.peer_id == peer_id) {
        Some(msg_channel) => (msg_channel.conn_id, msg_channel.receiver.clone()),
        None => {
            let (sender, receiver) = unbounded_channel();
            let receiver = Arc::new(TokioMutex::new(receiver));
            let receiver2 = receiver.clone();
            let conn_id = get_conn_id();
            let msg_channel = MsgChannel {
                peer_id: peer_id.to_owned(),
                conn_id,
                sender,
                receiver,
            };
            lock.push(msg_channel);
            (conn_id, receiver2)
        }
    }
}""",
         """pub fn get_rx_cliprdr_client(
    peer_id: &str,
) -> (i32, Arc<TokioMutex<UnboundedReceiver<ClipboardFile>>>) {
    // chuanyue v17: never reuse the previous round's locked TokioMutex<UnboundedReceiver> across reconnects
    let mut lock = VEC_MSG_CHANNEL.write().unwrap();
    lock.retain(|x| x.peer_id != peer_id);
    let (sender, receiver) = unbounded_channel();
    let receiver = Arc::new(TokioMutex::new(receiver));
    let receiver2 = receiver.clone();
    let conn_id = get_conn_id();
    let msg_channel = MsgChannel {
        peer_id: peer_id.to_owned(),
        conn_id,
        sender,
        receiver,
    };
    lock.push(msg_channel);
    (conn_id, receiver2)
}"""),
    ], src)

    # 2) src/client/io_loop.rs：Data::Close 限时 300ms + 立即移除旧剪贴板通道 + receiver 关闭即退出
    edit("src/client/io_loop.rs", [
        ("""                        d = self.receiver.recv() => {
                            if let Some(d) = d {
                                if !self.handle_msg_from_ui(d, &mut peer).await {
                                    break;
                                }
                            }
                        }""",
         """                        d = self.receiver.recv() => {
                            if let Some(d) = d {
                                if !self.handle_msg_from_ui(d, &mut peer).await {
                                    break;
                                }
                            } else {
                                log::info!("[CY-RECONNECT] old_loop_exit reason=ui_channel_closed");
                                break;
                            }
                        }"""),
        ("""            Data::Close => {
                self.send_close_reason(peer, "").await;
                return false;
            }""",
         """            Data::Close => {
                // chuanyue v17: bound close-reason send and drop old cliprdr channel immediately
                log::info!("[CY-RECONNECT] old_loop_closing_on_data_close");
                let _ = tokio::time::timeout(
                    Duration::from_millis(300),
                    self.send_close_reason(peer, ""),
                )
                .await;
                #[cfg(any(target_os = "windows", feature = "unix-file-copy-paste"))]
                if self.client_conn_id != 0 {
                    clipboard::remove_channel_by_conn_id(self.client_conn_id);
                }
                return false;
            }"""),
    ], src)

    # 3) src/ui_session_interface.rs：发送 Data::Close 后立刻清空旧 sender 引用，并在后台线程短暂缓冲 120ms 再启动新 io_loop
    edit("src/ui_session_interface.rs", [
        ("""                ConnectionState::Connected => self.send(Data::Close),""",
         """                ConnectionState::Connected => {
                    self.send(Data::Close);
                    *self.sender.write().unwrap() = None;
                }"""),
        ("""        *lock = Some(std::thread::spawn(move || {
            io_loop(cloned, round);
        }));""",
         """        *lock = Some(std::thread::spawn(move || {
            // chuanyue v17: give the previous round a brief window on the background thread to close cleanly
            std::thread::sleep(std::time::Duration::from_millis(120));
            io_loop(cloned, round);
        }));"""),
    ], src)


def apply_v19_p2p_and_smooth_encode(src: Path):
    """v19：三档优先级 P2P 竞速（UDP/IPv6/WebRTC 优先于 Direct TCP 650ms）+ 放宽打洞超时 + 提升 1080P+ 基准码率。"""
    # 1) src/client.rs：新增独立 race_transports_ranked（不改动原 race_transports_prefer_webrtc 签名）并放宽打洞等待窗口
    edit("src/client.rs", [
        ("""// A peer decides how many ICE candidates it sends, and the rendezvous route that carries them is""",
         """/// chuanyue v19: race preferred UDP/IPv6/WebRTC transport against fallback Direct TCP/Relay.
/// Rank: 2 = P2P non-TCP (UDP/KCP IPv4/IPv6 or WebRTC ICE), 1 = Direct TCP, 0 = Relay.
async fn race_transports_ranked<'a, T: 'a>(
    preferred_fut: BoxFuture<'a, ResultType<T>>,
    others: Vec<BoxFuture<'a, ResultType<T>>>,
    direct_tcp_hold_ms: u64,
    relay_hold_ms: u64,
    rank: impl Fn(&T) -> u8,
) -> ResultType<T> {
    let mut preferred_fut = Some(preferred_fut);
    let mut others_fut = Some(select_ok(others));
    let mut held: Option<(u8, T)> = None;
    let mut preferred_err: Option<hbb_common::anyhow::Error> = None;
    let mut others_err: Option<hbb_common::anyhow::Error> = None;
    let window = tokio::time::sleep(Duration::from_millis(relay_hold_ms));
    tokio::pin!(window);
    let mut window_started = false;
    loop {
        tokio::select! {
            res = async {
                match preferred_fut.as_mut() {
                    Some(fut) => fut.await,
                    None => std::future::pending().await,
                }
            }, if preferred_fut.is_some() => {
                preferred_fut = None;
                match res {
                    Ok(conn) => {
                        let r = rank(&conn);
                        if r >= 2 || others_fut.is_none() {
                            return match held.take() {
                                Some((hr, hc)) if hr > r => Ok(hc),
                                _ => Ok(conn),
                            };
                        }
                        let should_replace = match held.as_ref() {
                            None => true,
                            Some((hr, _)) => r > *hr,
                        };
                        if should_replace {
                            let hold_ms = if r == 1 { direct_tcp_hold_ms } else { relay_hold_ms };
                            held = Some((r, conn));
                            window.as_mut().reset(Instant::now() + Duration::from_millis(hold_ms));
                            window_started = true;
                        }
                    }
                    Err(e) => {
                        if let Some((hr, hc)) = held.take() {
                            if others_fut.is_none() || hr >= 1 {
                                return Ok(hc);
                            }
                            held = Some((hr, hc));
                        }
                        match others_err.take() {
                            Some(oe) => {
                                log::warn!("fallback leg also failed: {}", oe);
                                return Err(e);
                            }
                            None if others_fut.is_none() => return Err(e),
                            None => preferred_err = Some(e),
                        }
                    }
                }
            }
            res = async {
                match others_fut.as_mut() {
                    Some(fut) => fut.await,
                    None => std::future::pending().await,
                }
            }, if others_fut.is_some() => {
                others_fut = None;
                match res {
                    Ok((conn, unfinished)) => {
                        let r = rank(&conn);
                        if r >= 2 {
                            return Ok(conn);
                        }
                        if preferred_fut.is_none() && unfinished.is_empty() {
                            return match held.take() {
                                Some((hr, hc)) if hr > r => Ok(hc),
                                _ => Ok(conn),
                            };
                        }
                        let should_replace = match held.as_ref() {
                            None => true,
                            Some((hr, _)) => r > *hr,
                        };
                        if should_replace {
                            let hold_ms = if r == 1 { direct_tcp_hold_ms } else { relay_hold_ms };
                            held = Some((r, conn));
                            window.as_mut().reset(Instant::now() + Duration::from_millis(hold_ms));
                            window_started = true;
                        }
                        if !unfinished.is_empty() {
                            others_fut = Some(select_ok(unfinished));
                        }
                    }
                    Err(e) => match preferred_err.take() {
                        Some(pe) => match held.take() {
                            Some((_, hc)) => return Ok(hc),
                            None => {
                                log::warn!("preferred leg also failed: {}", pe);
                                return Err(e);
                            }
                        },
                        None if preferred_fut.is_none() => match held.take() {
                            Some((_, hc)) => return Ok(hc),
                            None => return Err(e),
                        },
                        None => others_err = Some(e),
                    },
                }
            }
            _ = &mut window, if window_started => {
                if let Some((_, hc)) = held.take() {
                    return Ok(hc);
                }
                window_started = false;
            }
        }
    }
}

// A peer decides how many ICE candidates it sends, and the rendezvous route that carries them is"""),
        ("""        if has_webrtc_offerer {
            return race_transports_prefer_webrtc(
                preferred_fut,
                vec![fallback_fut],
                Self::relay_fallback_delay_ms(),
                |result| result.0 .1,
            )
            .await;
        }
        let connect_futures = vec![preferred_fut, fallback_fut];
        match select_ok(connect_futures).await {
            Ok(conn) => Ok((conn.0 .0, conn.0 .1, conn.0 .2)),
            Err(e) => Err(e),
        }""",
         """        // chuanyue v19: give UDP/IPv6/WebRTC a 650ms preference window over Direct TCP and full window over Relay
        let _ = has_webrtc_offerer;
        return race_transports_ranked(
            preferred_fut,
            vec![fallback_fut],
            650,
            Self::relay_fallback_delay_ms(),
            |result| {
                if result.0 .1 {
                    if result.0 .4 != "TCP" {
                        2
                    } else {
                        1
                    }
                } else {
                    0
                }
            },
        )
        .await;"""),
        ("""    const RELAY_FALLBACK_DELAY_MS: u64 = 2500;""",
         """    // chuanyue v19: give cross-ISP UDP/WebRTC punch extra time before settling on relay
    const RELAY_FALLBACK_DELAY_MS: u64 = 3500;"""),
        ("""    const UDP_NAT_TEST_GRACE: Duration = Duration::from_millis(400);""",
         """    // chuanyue v19: wider NAT test grace for mobile/cross-ISP links
    const UDP_NAT_TEST_GRACE: Duration = Duration::from_millis(500);"""),
    ], src)

    # 2) src/common.rs：放宽 punch_udp 跨运营商探测窗口至 4 秒（成功仍百毫秒级秒回）
    edit("src/common.rs", [
        ("""    const MAX_TIME: Duration = Duration::from_secs(3);""",
         """    // chuanyue v19: allow 4s for cross-ISP/mobile NAT UDP hole opening
    const MAX_TIME: Duration = Duration::from_secs(4);"""),
    ], src)

    # 3) libs/scrap/src/common/codec.rs：上调 1600x900+ 基准码率，消除 1080P 平衡画质 1388kbps 瓶颈
    edit("libs/scrap/src/common/codec.rs", [
        ("""        (1600, 900, 1500),   // HD+, 1440k pixels
        (1920, 1080, 2073),  // 1080p, 2073k pixels
        (2048, 1080, 2200),  // 2K DCI, 2211k pixels
        (2560, 1440, 3000),  // 2K QHD, 3686k pixels
        (3440, 1440, 4000),  // UWQHD, 4953k pixels
        (3840, 2160, 5000),  // 4K UHD, 8294k pixels""",
         """        (1600, 900, 2200),   // HD+, chuanyue v19
        (1920, 1080, 3200),  // 1080p, chuanyue v19 (balanced ~2144kbps)
        (2048, 1080, 3400),  // 2K DCI, chuanyue v19
        (2560, 1440, 4500),  // 2K QHD, chuanyue v19
        (3440, 1440, 5500),  // UWQHD, chuanyue v19
        (3840, 2160, 7000),  // 4K UHD, chuanyue v19"""),
    ], src)


# ---------------- v24（2.0.0 第1批：手机办公体验升级 + 备注防丢失与幽灵设备清理） ----------------
def apply_v24_office_and_alias_fixes(src: Path, android_controller_only: bool = False):
    """v24 六项核心升级：
    1. 根治多端备注无故消失（LegacyAb::syncFromRecent 先拉后并防全量覆写 + 本地持久备注表）+ 一键删除幽灵/离线旧设备
    2. 手机竖屏可拖拽上下分屏（上画面、下操控）+ 软键盘弹出绝不遮挡底部输入区
    3. 双向防卡键（手机/桌面切后台失焦退出释放修饰键与拖拽锁 + 被控端 Rust 断线兜底 release_all_keys_on_disconnect）
    4. 可编辑文字草稿箱升级（零权限系统语音 + 严格区分仅发文字/仅发回车/发送并回车 + 30 条草稿历史 + 非破坏性纠错芯片）
    5. 安卓系统「分享 → 川岳远程」零权限直传文件到远程桌面「川岳接收文件」文件夹（_1 防覆盖）
    6. 一键脱敏排障报告（严格白名单字段，双端可预览复制）
    """

    def _write_if_changed(rel: str, content: str):
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists() or p.read_text(encoding="utf-8") != content:
            p.write_text(content, encoding="utf-8")
            changed.append(rel)

    # ---------- 1) 通用设备备注持久化与安全增删工具 chuanyue_peer_store.dart ----------
    peer_store_dart = r"""import 'dart:convert';

import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/models/ab_model.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/peer_model.dart';
import 'package:flutter_hbb/models/platform_model.dart';

class ChuanyueRenameResult {
  final bool localSaved;
  final bool cloudSynced;
  final String message;

  const ChuanyueRenameResult({
    required this.localSaved,
    required this.cloudSynced,
    required this.message,
  });
}

class ChuanyueDeleteResult {
  final bool cloudDeleted;
  final bool localDeleted;
  final String message;

  const ChuanyueDeleteResult({
    required this.cloudDeleted,
    required this.localDeleted,
    required this.message,
  });
}

class ChuanyuePeerStore {
  static const String _keyAliasesJson = 'cy_peer_aliases_json';

  static Map<String, String> loadAliases() {
    try {
      final raw = bind.mainGetLocalOption(key: _keyAliasesJson);
      if (raw.trim().isEmpty) return {};
      final decoded = jsonDecode(raw);
      if (decoded is Map) {
        final out = <String, String>{};
        decoded.forEach((k, v) {
          final id = k.toString().trim();
          final val = v.toString().trim();
          if (id.isNotEmpty && val.isNotEmpty) {
            out[id] = val;
          }
        });
        return out;
      }
    } catch (_) {}
    return {};
  }

  static void _saveAliases(Map<String, String> map) {
    try {
      final clean = <String, String>{};
      map.forEach((k, v) {
        final id = k.trim();
        final val = v.trim();
        if (id.isNotEmpty && val.isNotEmpty) {
          clean[id] = val;
        }
      });
      bind.mainSetLocalOption(key: _keyAliasesJson, value: jsonEncode(clean));
    } catch (_) {}
  }

  static String getAlias(String peerId) {
    final id = peerId.trim();
    if (id.isEmpty) return '';
    return loadAliases()[id] ?? '';
  }

  static void setAlias(String peerId, String alias) {
    final id = peerId.trim();
    if (id.isEmpty) return;
    final map = loadAliases();
    final trimmed = alias.trim();
    if (trimmed.isEmpty) {
      map.remove(id);
    } else {
      map[id] = trimmed;
    }
    _saveAliases(map);
  }

  static void removeAlias(String peerId) {
    final id = peerId.trim();
    if (id.isEmpty) return;
    final map = loadAliases();
    if (map.remove(id) != null) {
      _saveAliases(map);
    }
  }

  static String resolveDisplayName(Peer peer, Map<String, String> overrides) {
    if (overrides.containsKey(peer.id)) {
      final ov = (overrides[peer.id] ?? '').trim();
      if (ov.isNotEmpty) return ov;
      if (peer.hostname.trim().isNotEmpty) return peer.hostname.trim();
      if (peer.username.trim().isNotEmpty) return peer.username.trim();
      return peer.id;
    }
    final cloudAlias = peer.alias.trim();
    if (cloudAlias.isNotEmpty) {
      return cloudAlias;
    }
    final localAlias = getAlias(peer.id);
    if (localAlias.isNotEmpty) {
      return localAlias;
    }
    if (peer.hostname.trim().isNotEmpty) return peer.hostname.trim();
    if (peer.username.trim().isNotEmpty) return peer.username.trim();
    return peer.id;
  }

  /// 将云端返回的非空备注增量回写到本地持久化缓存（不覆写已有的非空本地备注为空）
  static void mirrorCloudAliases(Iterable<Peer> peers, Map<String, String> overrides) {
    final map = loadAliases();
    bool dirty = false;
    for (final p in peers) {
      final id = p.id.trim();
      final a = p.alias.trim();
      if (id.isNotEmpty && a.isNotEmpty && map[id] != a) {
        map[id] = a;
        overrides[id] = a;
        dirty = true;
      }
    }
    if (dirty) {
      _saveAliases(map);
    }
  }

  static Future<ChuanyueRenameResult> renamePeerEverywhere(
    Peer peer,
    String newAlias,
  ) async {
    final trimmed = newAlias.trim();
    setAlias(peer.id, trimmed);
    try {
      await bind.mainSetPeerAlias(id: peer.id, alias: trimmed);
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}

    bool isLogged = gFFI.userModel.isLogin;
    if (!isLogged) {
      return ChuanyueRenameResult(
        localSaved: true,
        cloudSynced: false,
        message: trimmed.isEmpty
            ? '已恢复默认名称（仅本机生效，登录后可同步云端）'
            : '已在本机保存备注「$trimmed」（未登录，暂未同步云端）',
      );
    }

    bool cloudOk = false;
    String errDetail = '';
    bool foundInAb = false;
    try {
      for (final ab in gFFI.abModel.addressbooks.values) {
        if (!ab.canWrite()) continue;
        if (ab.peers.any((e) => e.id == peer.id)) {
          foundInAb = true;
          final ok = await ab.changeAlias(id: peer.id, alias: trimmed);
          if (ok) {
            cloudOk = true;
            ab.peers.refresh();
          } else {
            errDetail = '地址簿写入失败';
          }
        }
      }
      if (!foundInAb) {
        BaseAb? targetAb;
        if (gFFI.abModel.current.canWrite()) {
          targetAb = gFFI.abModel.current;
        } else {
          for (final ab in gFFI.abModel.addressbooks.values) {
            if (ab.canWrite()) {
              targetAb = ab;
              break;
            }
          }
        }
        if (targetAb != null) {
          final addErr = await targetAb.addPeers([
            {
              'id': peer.id,
              'username': peer.username,
              'hostname': peer.hostname,
              'platform': peer.platform,
              'alias': trimmed,
              'tags': <String>[],
            }
          ]);
          if (addErr == null || addErr.isEmpty) {
            cloudOk = true;
            targetAb.peers.refresh();
          } else {
            errDetail = addErr;
          }
        } else {
          errDetail = '当前账号无可用可写地址簿';
        }
      }
      if (cloudOk) {
        gFFI.abModel.currentAbPeers.refresh();
      }
    } catch (e) {
      errDetail = e.toString();
    }

    if (cloudOk) {
      return ChuanyueRenameResult(
        localSaved: true,
        cloudSynced: true,
        message: trimmed.isEmpty
            ? '已恢复默认设备名并同步到云端'
            : '已修改备注为「$trimmed」并同步到云端',
      );
    }
    return ChuanyueRenameResult(
      localSaved: true,
      cloudSynced: false,
      message: '本机已保存备注，但云端同步失败：${errDetail.isEmpty ? '请稍后下拉刷新重试' : errDetail}',
    );
  }

  static Future<ChuanyueDeleteResult> deletePeerEverywhere(Peer peer) async {
    bool cloudDeleted = true;
    String cloudErr = '';
    if (gFFI.userModel.isLogin) {
      for (final ab in gFFI.abModel.addressbooks.values) {
        if (!ab.canWrite()) continue;
        if (ab.peers.any((e) => e.id == peer.id)) {
          try {
            final ok = await ab.deletePeers([peer.id]);
            if (!ok) {
              cloudDeleted = false;
              cloudErr = '云端地址簿移除失败';
            } else {
              ab.peers.refresh();
            }
          } catch (e) {
            cloudDeleted = false;
            cloudErr = e.toString();
          }
        }
      }
      try {
        gFFI.abModel.currentAbPeers.refresh();
      } catch (_) {}
    }

    bool localDeleted = true;
    try {
      await bind.mainRemovePeer(id: peer.id);
    } catch (_) {
      localDeleted = false;
    }
    try {
      await bind.mainRemoveDiscovered(id: peer.id);
    } catch (_) {}
    try {
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}
    removeAlias(peer.id);

    if (cloudDeleted && localDeleted) {
      return ChuanyueDeleteResult(
        cloudDeleted: true,
        localDeleted: true,
        message: '已移除设备 ${peer.id}（本机与云端均已清理）',
      );
    }
    return ChuanyueDeleteResult(
      cloudDeleted: cloudDeleted,
      localDeleted: localDeleted,
      message: cloudDeleted
          ? '已从云端移除，但本机列表清理失败'
          : '本机已移除，但云端同步失败：${cloudErr.isEmpty ? '请检查网络后重试' : cloudErr}',
    );
  }
}
"""
    _write_if_changed("flutter/lib/common/widgets/chuanyue_peer_store.dart", peer_store_dart)

    # ---------- 2) 一键脱敏排障报告 chuanyue_diag_report.dart（严格白名单） ----------
    diag_report_dart = r"""import 'package:flutter/foundation.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/common/widgets/chuanyue_updater.dart';
import 'package:flutter_hbb/consts.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/peer_model.dart';
import 'package:flutter_hbb/models/platform_model.dart';

String _maskHost(String raw) {
  final t = raw.trim();
  if (t.isEmpty) return '(未配置)';
  final uri = Uri.tryParse(t.contains('://') ? t : 'https://$t');
  final host = (uri != null && uri.host.isNotEmpty) ? uri.host : t;
  final ipv4 = RegExp(r'^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$').firstMatch(host);
  if (ipv4 != null) {
    return '${ipv4.group(1)}.${ipv4.group(2)}.*.*';
  }
  final parts = host.split('.');
  if (parts.length >= 3) {
    return '${parts.first}.***.${parts.last}';
  }
  if (parts.length == 2) {
    final p0 = parts[0];
    return '${p0.length > 2 ? p0.substring(0, 2) : p0}***.${parts[1]}';
  }
  return host.length > 3 ? '${host.substring(0, 2)}***' : '***';
}

String _maskId(String id) {
  final t = id.trim();
  if (t.length <= 4) return '****';
  return '${t.substring(0, 3)}***${t.substring(t.length - 3)}';
}

Future<String> buildChuanyueDiagReport({
  String? activePeerId,
  String? connLabel,
  Iterable<Peer>? peersSnapshot,
}) async {
  final lines = <String>[];
  lines.add('=== 川岳远程 脱敏排障报告 ===');
  lines.add('时间：${DateTime.now().toIso8601String()}');
  lines.add('版本：$kChuanyueVersionLabel（Build $kChuanyueBuild）');

  String plat = 'Unknown';
  if (kIsWeb) {
    plat = 'Web';
  } else if (isWindows) {
    plat = 'Windows Desktop';
  } else if (isAndroid) {
    plat = 'Android Pure Controller';
  } else if (isMacOS) {
    plat = 'macOS';
  } else if (isLinux) {
    plat = 'Linux';
  }
  lines.add('平台：$plat');
  lines.add('账号状态：${gFFI.userModel.isLogin ? '已登录' : '未登录'}');

  try {
    final api = await bind.mainGetApiServer();
    lines.add('API 网关（脱敏）：${_maskHost(api)}');
  } catch (_) {}

  try {
    final udpPunch = bind.mainGetOptionSync(key: 'enable-udp-punch');
    final ipv6Punch = bind.mainGetOptionSync(key: 'enable-ipv6-punch');
    final webrtc = bind.mainGetOptionSync(key: 'enable-webrtc');
    final directSrv = bind.mainGetOptionSync(key: 'direct-server');
    final hwCodec = bind.mainGetOptionSync(key: 'enable-hwcodec');
    final fps = bind.mainGetUserDefaultOption(key: 'custom-fps');
    final quality = bind.mainGetUserDefaultOption(key: 'image_quality');
    lines.add('UDP 打洞：${udpPunch.isEmpty ? '默认(开)' : udpPunch} | IPv6 打洞：${ipv6Punch.isEmpty ? '默认(开)' : ipv6Punch} | WebRTC：${webrtc.isEmpty ? '默认(开)' : webrtc}');
    lines.add('明文直连：${directSrv.isEmpty ? '默认(关)' : directSrv} | 硬编解码：${hwCodec.isEmpty ? '默认(开)' : hwCodec}');
    lines.add('画质预设：${quality.isEmpty ? 'balanced' : quality} | 目标帧率：${fps.isEmpty ? '60' : fps} FPS');
  } catch (_) {}

  if (activePeerId != null && activePeerId.trim().isNotEmpty) {
    lines.add('当前会话目标（脱敏）：${_maskId(activePeerId)}');
  }
  if (connLabel != null && connLabel.trim().isNotEmpty) {
    lines.add('当前连接通道：$connLabel');
  }

  final all = <String, Peer>{};
  for (final p in gFFI.abModel.allPeers()) {
    if (p.id.isNotEmpty) all[p.id] = p;
  }
  if (peersSnapshot != null) {
    for (final p in peersSnapshot) {
      if (p.id.isNotEmpty) all[p.id] = p;
    }
  }
  final total = all.length;
  final online = all.values.where((p) => p.online).length;
  lines.add('设备统计：总数 $total / 在线 $online / 离线 ${total - online}');
  if (total > 0) {
    final samples = all.values.take(15).map((p) {
      final st = p.online ? '在线' : '离线';
      final os = p.platform.trim().isEmpty ? '-' : p.platform.trim();
      return '  - ${_maskId(p.id)} [$st | $os]';
    });
    lines.addAll(samples);
  }
  lines.add('隐私声明：已严格白名单脱敏，不含密码、Token、完整 IP、本地路径与私钥。');
  return lines.join('\n');
}

Future<void> showChuanyueDiagReportDialog(
  BuildContext context, {
  String? activePeerId,
  String? connLabel,
  Iterable<Peer>? peersSnapshot,
}) async {
  final report = await buildChuanyueDiagReport(
    activePeerId: activePeerId,
    connLabel: connLabel,
    peersSnapshot: peersSnapshot,
  );
  if (!context.mounted) return;
  await showDialog<void>(
    context: context,
    builder: (ctx) => AlertDialog(
      title: const Text('一键脱敏排障报告'),
      content: SizedBox(
        width: 440,
        child: SingleChildScrollView(
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              const Text(
                '以下内容已脱敏（无密码、无 Token、无完整 IP 与本机路径），确认后可一键复制发送给管理员排查。',
                style: TextStyle(fontSize: 12, color: Color(0xFF64748B)),
              ),
              const SizedBox(height: 10),
              Container(
                width: double.infinity,
                padding: const EdgeInsets.all(10),
                decoration: BoxDecoration(
                  color: const Color(0xFFF1F5F9),
                  borderRadius: BorderRadius.circular(8),
                  border: Border.all(color: const Color(0xFFE2E8F0)),
                ),
                child: SelectableText(
                  report,
                  style: const TextStyle(
                    fontFamily: 'monospace',
                    fontSize: 11.5,
                    color: Color(0xFF0F172A),
                    height: 1.4,
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.of(ctx).pop(),
          child: const Text('关闭'),
        ),
        ElevatedButton.icon(
          icon: const Icon(Icons.copy_rounded, size: 16),
          label: const Text('一键复制报告'),
          onPressed: () async {
            await Clipboard.setData(ClipboardData(text: report));
            if (ctx.mounted) Navigator.of(ctx).pop();
            showToast('已复制脱敏排障报告');
          },
        ),
      ],
    ),
  );
}
"""
    _write_if_changed("flutter/lib/common/widgets/chuanyue_diag_report.dart", diag_report_dart)

    # ---------- 3) 安卓系统「分享 → 川岳远程」零权限接收队列 chuanyue_share_receiver.dart ----------
    share_receiver_dart = r"""import 'dart:io';

import 'package:flutter/foundation.dart';

class ChuanyuePendingShareTask {
  final String peerId;
  final List<String> filePaths;
  final String text;
  final bool openTextSender;

  const ChuanyuePendingShareTask({
    required this.peerId,
    this.filePaths = const [],
    this.text = '',
    this.openTextSender = false,
  });
}

class ChuanyueShareQueue {
  static ChuanyuePendingShareTask? _pending;

  static void enqueue(ChuanyuePendingShareTask task) {
    _pending = task;
  }

  static ChuanyuePendingShareTask? peekForPeer(String peerId) {
    if (_pending != null && _pending!.peerId == peerId) {
      return _pending;
    }
    return null;
  }

  static ChuanyuePendingShareTask? takeForPeer(String peerId) {
    final t = peekForPeer(peerId);
    if (t != null) {
      _pending = null;
    }
    return t;
  }

  static void cleanupTempFiles(List<String> paths) {
    if (kIsWeb) return;
    for (final p in paths) {
      try {
        if (!p.contains('/cy_shared/') && !p.contains('\\cy_shared\\')) {
          continue;
        }
        final f = File(p);
        if (f.existsSync()) {
          f.deleteSync();
        }
      } catch (_) {}
    }
  }
}
"""
    _write_if_changed("flutter/lib/mobile/widgets/chuanyue_share_receiver.dart", share_receiver_dart)

    # ---------- 4) 修复 ab_model.dart：LegacyAb::syncFromRecent 先拉取再合并，绝不拿旧缓存覆盖云端非空备注 ----------
    edit("flutter/lib/models/ab_model.dart", [
        ("""class LegacyAb extends BaseAb {
  bool get emtpy => peers.isEmpty && tags.isEmpty;
  // licensedDevices is obtained from personal ab, shared ab restrict it in server
  var licensedDevices = 0;""",
         """class LegacyAb extends BaseAb {
  bool get emtpy => peers.isEmpty && tags.isEmpty;
  // licensedDevices is obtained from personal ab, shared ab restrict it in server
  var licensedDevices = 0;
  bool _cySyncingFromRecent = false;"""),
        ("""  @override
  Future<void> syncFromRecent(List<Peer> recents) async {
    bool peerSyncEqual(Peer a, Peer b) {
      return a.hash == b.hash &&
          a.username == b.username &&
          a.platform == b.platform &&
          a.hostname == b.hostname &&
          a.alias == b.alias;
    }

    bool needSync = false;
    for (var i = 0; i < recents.length; i++) {
      var r = recents[i];
      var index = peers.indexWhere((e) => e.id == r.id);
      if (index < 0) {
        if (!isFull()) {
          peers.add(r);
          needSync = true;
        }
      } else {
        Peer old = Peer.copy(peers[index]);
        _merge(r, peers[index]);
        if (!peerSyncEqual(peers[index], old)) {
          needSync = true;
        }
      }
    }
    if (needSync) {
      await pushAb(toastIfSucc: false, toastIfFail: false);
      gFFI.abModel._refreshTab();
    }
    // Pull cannot be used for sync to avoid cyclic sync.
  }""",
         """  @override
  Future<void> syncFromRecent(List<Peer> recents) async {
    if (_cySyncingFromRecent) return;
    _cySyncingFromRecent = true;
    try {
      bool peerSyncEqual(Peer a, Peer b) {
        return a.hash == b.hash &&
            a.username == b.username &&
            a.platform == b.platform &&
            a.hostname == b.hostname &&
            a.alias == b.alias;
      }

      // chuanyue v24: snapshot non-empty local aliases, pull latest cloud ab first
      // so stale devices never wipe out aliases edited on another client.
      final localAliases = <String, String>{};
      for (final p in peers) {
        if (p.alias.trim().isNotEmpty) {
          localAliases[p.id] = p.alias.trim();
        }
      }
      final pullOk = await pullAbImpl(quiet: true);
      if (!pullOk) {
        return;
      }

      bool needSync = false;
      for (var i = 0; i < recents.length; i++) {
        var r = Peer.copy(recents[i]);
        final savedLocalAlias = localAliases[r.id];
        if (r.alias.trim().isEmpty &&
            savedLocalAlias != null &&
            savedLocalAlias.isNotEmpty) {
          r.alias = savedLocalAlias;
        }
        var index = peers.indexWhere((e) => e.id == r.id);
        if (index < 0) {
          if (!isFull()) {
            peers.add(r);
            needSync = true;
          }
        } else {
          Peer old = Peer.copy(peers[index]);
          _merge(r, peers[index]);
          if (peers[index].alias.trim().isEmpty &&
              savedLocalAlias != null &&
              savedLocalAlias.isNotEmpty) {
            peers[index].alias = savedLocalAlias;
          }
          if (!peerSyncEqual(peers[index], old)) {
            needSync = true;
          }
        }
      }
      if (needSync) {
        await pushAb(toastIfSucc: false, toastIfFail: false);
        gFFI.abModel._refreshTab();
      }
    } finally {
      _cySyncingFromRecent = false;
    }
  }"""),
        ("""    p.alias = p.alias.isEmpty ? r.alias : p.alias;""",
         """    p.alias = p.alias.trim().isEmpty ? r.alias.trim() : p.alias;"""),
    ], src)

    # ---------- 5) 更新桌面端 chuanyue_desktop_workspace.dart（持久备注 + 删除设备 + 排障报告） ----------
    edit("flutter/lib/desktop/widgets/chuanyue_desktop_workspace.dart", [
        ("import 'package:flutter_hbb/common/widgets/chuanyue_updater.dart';",
         "import 'package:flutter_hbb/common/widgets/chuanyue_diag_report.dart';\nimport 'package:flutter_hbb/common/widgets/chuanyue_peer_store.dart';\nimport 'package:flutter_hbb/common/widgets/chuanyue_updater.dart';"),
        ("""  @override
  void initState() {
    super.initState();
    _peersLoader.init(setState);""",
         """  @override
  void initState() {
    super.initState();
    _aliasOverrides.addAll(ChuanyuePeerStore.loadAliases());
    _peersLoader.init(setState);"""),
        ("""    addAll(gFFI.abModel.allPeers());
    addAll(_peersLoader.peers);""",
         """    final cloudPeers = gFFI.abModel.allPeers();
    ChuanyuePeerStore.mirrorCloudAliases(cloudPeers, _aliasOverrides);
    addAll(cloudPeers);
    addAll(_peersLoader.peers);"""),
        ("""  String _displayPeerName(Peer p) {
    if (_aliasOverrides.containsKey(p.id)) {
      final ov = (_aliasOverrides[p.id] ?? '').trim();
      if (ov.isNotEmpty) return ov;
      if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
      if (p.username.trim().isNotEmpty) return p.username.trim();
      return p.id;
    }
    if (p.alias.trim().isNotEmpty) return p.alias.trim();
    if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
    if (p.username.trim().isNotEmpty) return p.username.trim();
    return p.id;
  }""",
         """  String _displayPeerName(Peer p) {
    return ChuanyuePeerStore.resolveDisplayName(p, _aliasOverrides);
  }

  Future<void> _confirmAndDeletePeer(BuildContext context, Peer peer) async {
    final name = _displayPeerName(peer);
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('删除 / 移除设备'),
        content: SizedBox(
          width: 360,
          child: Text(
            '确定移除「$name」（ID：${peer.id}）？\\n\\n将同时从本机列表与云端地址簿移除，不再自动恢复。',
            style: const TextStyle(fontSize: 13.5, height: 1.45),
          ),
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('取消'),
          ),
          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFFDC2626),
              foregroundColor: Colors.white,
            ),
            onPressed: () => Navigator.of(ctx).pop(true),
            child: const Text('确认删除'),
          ),
        ],
      ),
    );
    if (ok != true) return;
    final res = await ChuanyuePeerStore.deletePeerEverywhere(peer);
    if (mounted) {
      setState(() {
        _aliasOverrides.remove(peer.id);
        if (_selectedPeerId == peer.id) {
          _selectedPeerId = '';
        }
      });
    }
    _peersLoader.getAllPeers();
    showToast(res.message);
  }"""),
        ("""    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    try {
      if (gFFI.abModel.idContainByCurrent(peer.id)) {
        await gFFI.abModel.changeAlias(id: peer.id, alias: newName);
      } else {
        for (final ab in gFFI.abModel.addressbooks.values) {
          if (ab.canWrite() && ab.peers.any((e) => e.id == peer.id)) {
            await ab.changeAlias(id: peer.id, alias: newName);
            ab.peers.refresh();
          }
        }
      }
    } catch (_) {}
    try {
      await bind.mainSetPeerAlias(id: peer.id, alias: newName);
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}
    _peersLoader.getAllPeers();
    showToast(newName.isEmpty ? '已恢复默认设备名' : '已将备注修改为：$newName');""",
         """    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    final res = await ChuanyuePeerStore.renamePeerEverywhere(peer, newName);
    _peersLoader.getAllPeers();
    showToast(res.message);"""),
        ("""          items: const [
            PopupMenuItem(value: 'connect', child: Text('进入桌面')),
            PopupMenuItem(value: 'rename', child: Text('修改备注名称')),
            PopupMenuItem(value: 'copy', child: Text('复制设备 ID')),
          ],
        );
        if (!mounted || action == null) return;
        if (action == 'connect') {
          connect(context, peer.id);
        } else if (action == 'rename') {
          await _showRenamePeerDialog(context, peer);
        } else if (action == 'copy') {
          Clipboard.setData(ClipboardData(text: peer.id));
          showToast('已复制设备 ID：${peer.id}');
        }""",
         """          items: const [
            PopupMenuItem(value: 'connect', child: Text('进入桌面')),
            PopupMenuItem(value: 'rename', child: Text('修改备注名称')),
            PopupMenuItem(value: 'copy', child: Text('复制设备 ID')),
            PopupMenuDivider(),
            PopupMenuItem(
              value: 'delete',
              child: Text('删除/移除设备', style: TextStyle(color: Color(0xFFDC2626))),
            ),
          ],
        );
        if (!mounted || action == null) return;
        if (action == 'connect') {
          connect(context, peer.id);
        } else if (action == 'rename') {
          await _showRenamePeerDialog(context, peer);
        } else if (action == 'copy') {
          Clipboard.setData(ClipboardData(text: peer.id));
          showToast('已复制设备 ID：${peer.id}');
        } else if (action == 'delete') {
          await _confirmAndDeletePeer(context, peer);
        }"""),
        ("""                    Tooltip(
                      message: '修改备注名称',
                      child: InkWell(
                        onTap: () => _showRenamePeerDialog(context, peer),
                        borderRadius: BorderRadius.circular(6),
                        child: const Padding(
                          padding: EdgeInsets.all(6),
                          child: Icon(Icons.edit_outlined,
                              size: 18, color: Color(0xFF64748B)),
                        ),
                      ),
                    ),""",
         """                    Tooltip(
                      message: '修改备注名称',
                      child: InkWell(
                        onTap: () => _showRenamePeerDialog(context, peer),
                        borderRadius: BorderRadius.circular(6),
                        child: const Padding(
                          padding: EdgeInsets.all(6),
                          child: Icon(Icons.edit_outlined,
                              size: 18, color: Color(0xFF64748B)),
                        ),
                      ),
                    ),
                    Tooltip(
                      message: '删除/移除此设备',
                      child: InkWell(
                        onTap: () => _confirmAndDeletePeer(context, peer),
                        borderRadius: BorderRadius.circular(6),
                        child: const Padding(
                          padding: EdgeInsets.all(6),
                          child: Icon(Icons.delete_outline_rounded,
                              size: 18, color: Color(0xFF94A3B8)),
                        ),
                      ),
                    ),"""),
        ("""                SizedBox(
                  width: double.infinity,
                  child: InkWell(
                    borderRadius: BorderRadius.circular(8),
                    onTap: DesktopTabPage.onAddSetting,
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                      child: Row(
                        children: [
                          Icon(Icons.settings_outlined,
                              size: 18, color: Color(0xFF475569)),
                          SizedBox(width: 8),
                          Text('设置',
                              style: TextStyle(
                                  fontSize: 13.5,
                                  color: Color(0xFF334155),
                                  fontWeight: FontWeight.w500)),
                        ],
                      ),
                    ),
                  ),
                ),""",
         """                Row(
                  children: [
                    Expanded(
                      child: InkWell(
                        borderRadius: BorderRadius.circular(8),
                        onTap: DesktopTabPage.onAddSetting,
                        child: const Padding(
                          padding:
                              EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                          child: Row(
                            children: [
                              Icon(Icons.settings_outlined,
                                  size: 17, color: Color(0xFF475569)),
                              SizedBox(width: 7),
                              Text('设置',
                                  style: TextStyle(
                                      fontSize: 13,
                                      color: Color(0xFF334155),
                                      fontWeight: FontWeight.w500)),
                            ],
                          ),
                        ),
                      ),
                    ),
                    InkWell(
                      borderRadius: BorderRadius.circular(8),
                      onTap: () => showChuanyueDiagReportDialog(
                        context,
                        peersSnapshot: _collectPeers(),
                      ),
                      child: const Tooltip(
                        message: '生成一键脱敏排障报告',
                        child: Padding(
                          padding:
                              EdgeInsets.symmetric(horizontal: 10, vertical: 8),
                          child: Row(
                            children: [
                              Icon(Icons.fact_check_outlined,
                                  size: 16, color: Color(0xFF475569)),
                              SizedBox(width: 4),
                              Text('排障报告',
                                  style: TextStyle(
                                      fontSize: 12,
                                      color: Color(0xFF475569))),
                            ],
                          ),
                        ),
                      ),
                    ),
                  ],
                ),"""),
    ], src)

    # ---------- 6) 更新手机端 chuanyue_mobile_home.dart（持久备注 + 删除设备 + 排障报告 + 零权限分享接收弹窗） ----------
    edit("flutter/lib/mobile/widgets/chuanyue_mobile_home.dart", [
        ("import 'package:flutter_hbb/common/widgets/login.dart';",
         "import 'package:flutter_hbb/common/widgets/chuanyue_diag_report.dart';\nimport 'package:flutter_hbb/common/widgets/chuanyue_peer_store.dart';\nimport 'package:flutter_hbb/common/widgets/login.dart';\nimport 'package:flutter_hbb/mobile/widgets/chuanyue_share_receiver.dart';"),
        ("class _ChuanyueMobileHomeTabState extends State<ChuanyueMobileHomeTab> {",
         "class _ChuanyueMobileHomeTabState extends State<ChuanyueMobileHomeTab> with WidgetsBindingObserver {"),
        ("""  Timer? _onlinePollTimer;

  @override
  void initState() {
    super.initState();
    _peersLoader.init(setState);""",
         """  Timer? _onlinePollTimer;
  Timer? _sharePollTimer;
  bool _shareSheetOpen = false;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _aliasOverrides.addAll(ChuanyuePeerStore.loadAliases());
    _peersLoader.init(setState);
    WidgetsBinding.instance.addPostFrameCallback((_) => _checkIncomingShare());
    _sharePollTimer = Timer.periodic(const Duration(seconds: 2), (_) {
      if (mounted && !_shareSheetOpen) {
        _checkIncomingShare();
      }
    });"""),
        ("""  @override
  void dispose() {
    _onlinePollTimer?.cancel();
    _peersLoader.clear();
    _idCtrl.dispose();
    super.dispose();
  }""",
         """  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed && mounted) {
      _checkIncomingShare();
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _sharePollTimer?.cancel();
    _onlinePollTimer?.cancel();
    _peersLoader.clear();
    _idCtrl.dispose();
    super.dispose();
  }

  Future<void> _checkIncomingShare() async {
    if (!isAndroid || !mounted || _shareSheetOpen) return;
    try {
      final raw = await gFFI.invokeMethodWithResult<dynamic>('cy_take_shared_payload');
      if (raw is! Map || !mounted) return;
      final filesRaw = raw['files'];
      final files = <String>[];
      if (filesRaw is List) {
        for (final item in filesRaw) {
          final p = item.toString().trim();
          if (p.isNotEmpty) files.add(p);
        }
      }
      final text = (raw['text'] ?? '').toString();
      if (files.isEmpty && text.trim().isEmpty) return;
      await _showIncomingSharePicker(files: files, text: text);
    } catch (_) {}
  }

  Future<void> _showIncomingSharePicker({
    required List<String> files,
    required String text,
  }) async {
    _shareSheetOpen = true;
    try {
      final peers = _collectPeers();
      final names = files.map((p) => p.split(RegExp(r'[/\\]')).last).toList();
      await showModalBottomSheet<void>(
        context: context,
        isScrollControlled: true,
        backgroundColor: Colors.white,
        shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(18)),
        ),
        builder: (ctx) {
          return SafeArea(
            child: Padding(
              padding: const EdgeInsets.fromLTRB(16, 14, 16, 18),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: [
                  Row(
                    children: [
                      const Icon(Icons.share_rounded, color: Color(0xFF2563EB), size: 20),
                      const SizedBox(width: 8),
                      Expanded(
                        child: Text(
                          files.isNotEmpty
                              ? '分享 ${files.length} 个文件到远程电脑'
                              : '分享文字到远程电脑',
                          style: const TextStyle(
                            fontSize: 16,
                            fontWeight: FontWeight.w700,
                            color: Color(0xFF0F172A),
                          ),
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 8),
                  Container(
                    padding: const EdgeInsets.all(10),
                    decoration: BoxDecoration(
                      color: const Color(0xFFF1F5F9),
                      borderRadius: BorderRadius.circular(10),
                    ),
                    child: Text(
                      files.isNotEmpty
                          ? names.take(4).join('\\n') +
                              (names.length > 4 ? '\\n…等共 ${names.length} 个文件' : '')
                          : text.trim(),
                      maxLines: 4,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontSize: 12.5, color: Color(0xFF334155)),
                    ),
                  ),
                  const SizedBox(height: 12),
                  const Text(
                    '选择目标电脑（文件将存入「桌面\\川岳接收文件」）：',
                    style: TextStyle(fontSize: 12.5, color: Color(0xFF64748B)),
                  ),
                  const SizedBox(height: 8),
                  if (peers.isEmpty)
                    const Padding(
                      padding: EdgeInsets.symmetric(vertical: 16),
                      child: Text(
                        '暂无已绑定电脑，请先登录川岳账号',
                        textAlign: TextAlign.center,
                        style: TextStyle(color: Color(0xFF94A3B8)),
                      ),
                    )
                  else
                    ConstrainedBox(
                      constraints: const BoxConstraints(maxHeight: 240),
                      child: ListView.builder(
                        shrinkWrap: true,
                        itemCount: peers.length,
                        itemBuilder: (_, idx) {
                          final p = peers[idx];
                          return ListTile(
                            dense: true,
                            leading: Icon(
                              _platformIcon(p),
                              color: p.online
                                  ? const Color(0xFF2563EB)
                                  : const Color(0xFF94A3B8),
                            ),
                            title: Text(_displayPeerName(p)),
                            subtitle: Text('ID: ${p.id} · ${p.online ? '在线' : '离线'}'),
                            trailing: const Icon(Icons.send_rounded,
                                size: 18, color: Color(0xFF2563EB)),
                            onTap: () async {
                              Navigator.of(ctx).pop();
                              if (files.isNotEmpty) {
                                ChuanyueShareQueue.enqueue(
                                  ChuanyuePendingShareTask(
                                    peerId: p.id,
                                    filePaths: files,
                                  ),
                                );
                              } else {
                                await Clipboard.setData(ClipboardData(text: text));
                                ChuanyueShareQueue.enqueue(
                                  ChuanyuePendingShareTask(
                                    peerId: p.id,
                                    text: text,
                                    openTextSender: true,
                                  ),
                                );
                              }
                              if (mounted) {
                                connect(context, p.id);
                              }
                            },
                          );
                        },
                      ),
                    ),
                  if (files.isEmpty && text.trim().isNotEmpty) ...[
                    const SizedBox(height: 6),
                    OutlinedButton.icon(
                      icon: const Icon(Icons.copy_rounded, size: 16),
                      label: const Text('仅复制到本机剪贴板'),
                      onPressed: () async {
                        await Clipboard.setData(ClipboardData(text: text));
                        if (ctx.mounted) Navigator.of(ctx).pop();
                        showToast('已复制分享文字');
                      },
                    ),
                  ],
                ],
              ),
            ),
          );
        },
      );
    } finally {
      _shareSheetOpen = false;
    }
  }"""),
        ("""    addAll(gFFI.abModel.allPeers());
    addAll(_peersLoader.peers);""",
         """    final cloudPeers = gFFI.abModel.allPeers();
    ChuanyuePeerStore.mirrorCloudAliases(cloudPeers, _aliasOverrides);
    addAll(cloudPeers);
    addAll(_peersLoader.peers);"""),
        ("""  String _displayPeerName(Peer p) {
    if (_aliasOverrides.containsKey(p.id)) {
      final ov = (_aliasOverrides[p.id] ?? '').trim();
      if (ov.isNotEmpty) return ov;
      if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
      if (p.username.trim().isNotEmpty) return p.username.trim();
      return p.id;
    }
    if (p.alias.trim().isNotEmpty) return p.alias.trim();
    if (p.hostname.trim().isNotEmpty) return p.hostname.trim();
    if (p.username.trim().isNotEmpty) return p.username.trim();
    return p.id;
  }""",
         """  String _displayPeerName(Peer p) {
    return ChuanyuePeerStore.resolveDisplayName(p, _aliasOverrides);
  }

  Future<void> _confirmAndDeletePeer(BuildContext context, Peer peer) async {
    final name = _displayPeerName(peer);
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('删除 / 移除设备'),
        content: Text(
          '确定移除「$name」（ID：${peer.id}）？\\n\\n将同时从本机列表与云端地址簿移除，不再自动恢复。',
        ),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(false),
            child: const Text('取消'),
          ),
          ElevatedButton(
            style: ElevatedButton.styleFrom(
              backgroundColor: const Color(0xFFDC2626),
              foregroundColor: Colors.white,
            ),
            onPressed: () => Navigator.of(ctx).pop(true),
            child: const Text('确认删除'),
          ),
        ],
      ),
    );
    if (ok != true) return;
    final res = await ChuanyuePeerStore.deletePeerEverywhere(peer);
    if (mounted) {
      setState(() => _aliasOverrides.remove(peer.id));
    }
    _peersLoader.getAllPeers();
    showToast(res.message);
  }"""),
        ("""    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    try {
      if (gFFI.abModel.idContainByCurrent(peer.id)) {
        await gFFI.abModel.changeAlias(id: peer.id, alias: newName);
      } else {
        for (final ab in gFFI.abModel.addressbooks.values) {
          if (ab.canWrite() && ab.peers.any((e) => e.id == peer.id)) {
            await ab.changeAlias(id: peer.id, alias: newName);
            ab.peers.refresh();
          }
        }
      }
    } catch (_) {}
    try {
      await bind.mainSetPeerAlias(id: peer.id, alias: newName);
      await bind.mainLoadRecentPeers();
      await bind.mainLoadFavPeers();
    } catch (_) {}
    _peersLoader.getAllPeers();
    showToast(newName.isEmpty ? '已恢复默认设备名' : '已修改备注为：$newName');""",
         """    if (mounted) {
      setState(() => _aliasOverrides[peer.id] = newName);
    }
    final res = await ChuanyuePeerStore.renamePeerEverywhere(peer, newName);
    _peersLoader.getAllPeers();
    showToast(res.message);"""),
        ("""                  InkWell(
                    onTap: _refreshAll,
                    borderRadius: BorderRadius.circular(8),
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Icon(Icons.refresh_rounded,
                              size: 15, color: Color(0xFF2563EB)),
                          SizedBox(width: 4),
                          Text(
                            '刷新状态',
                            style: TextStyle(
                              fontSize: 12.5,
                              color: Color(0xFF2563EB),
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),""",
         """                  InkWell(
                    onTap: () => showChuanyueDiagReportDialog(
                      context,
                      peersSnapshot: peers,
                    ),
                    borderRadius: BorderRadius.circular(8),
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Icon(Icons.fact_check_outlined,
                              size: 15, color: Color(0xFF64748B)),
                          SizedBox(width: 3),
                          Text(
                            '排障报告',
                            style: TextStyle(
                              fontSize: 12,
                              color: Color(0xFF64748B),
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),
                  const SizedBox(width: 6),
                  InkWell(
                    onTap: _refreshAll,
                    borderRadius: BorderRadius.circular(8),
                    child: const Padding(
                      padding:
                          EdgeInsets.symmetric(horizontal: 8, vertical: 4),
                      child: Row(
                        mainAxisSize: MainAxisSize.min,
                        children: [
                          Icon(Icons.refresh_rounded,
                              size: 15, color: Color(0xFF2563EB)),
                          SizedBox(width: 4),
                          Text(
                            '刷新状态',
                            style: TextStyle(
                              fontSize: 12.5,
                              color: Color(0xFF2563EB),
                              fontWeight: FontWeight.w500,
                            ),
                          ),
                        ],
                      ),
                    ),
                  ),"""),
        ("""              IconButton(
                icon: const Icon(Icons.edit_outlined,
                    size: 19, color: Color(0xFF64748B)),
                tooltip: '修改备注',
                onPressed: () => _showRenamePeerDialog(context, peer),
              ),""",
         """              PopupMenuButton<String>(
                icon: const Icon(Icons.more_vert_rounded,
                    size: 20, color: Color(0xFF64748B)),
                tooltip: '更多操作',
                onSelected: (v) {
                  if (v == 'rename') {
                    _showRenamePeerDialog(context, peer);
                  } else if (v == 'copy') {
                    Clipboard.setData(ClipboardData(text: peer.id));
                    showToast('已复制设备 ID：${peer.id}');
                  } else if (v == 'delete') {
                    _confirmAndDeletePeer(context, peer);
                  }
                },
                itemBuilder: (_) => const [
                  PopupMenuItem(value: 'rename', child: Text('修改备注名称')),
                  PopupMenuItem(value: 'copy', child: Text('复制设备 ID')),
                  PopupMenuDivider(),
                  PopupMenuItem(
                    value: 'delete',
                    child: Text('删除/移除设备',
                        style: TextStyle(color: Color(0xFFDC2626))),
                  ),
                ],
              ),"""),
    ], src)

    # ---------- 7) 扩展 chuanyue_remote_preferences.dart（竖屏分屏比例 + 30 条草稿历史） ----------
    edit("flutter/lib/mobile/widgets/chuanyue_remote_preferences.dart", [
        ("  static const String keyQuickCommands = 'cy_quick_commands_v1';",
         "  static const String keyQuickCommands = 'cy_quick_commands_v1';\n  static const String keyPortraitSplitRatio = 'cy_portrait_split_ratio';\n  static const String keyDraftHistory = 'cy_draft_history_json';"),
        ("""  static List<String> resetQuickCommands() {
    final defaults = List<String>.from(defaultQuickCommands);
    setQuickCommands(defaults);
    return defaults;
  }
}""",
         """  static List<String> resetQuickCommands() {
    final defaults = List<String>.from(defaultQuickCommands);
    setQuickCommands(defaults);
    return defaults;
  }

  /// 竖屏上下分屏比例（上半区桌面画面占比）：默认 0.54，限制在 [0.38, 0.72]
  static double getPortraitSplitRatio(String peerId) {
    final raw = _getPeer(peerId, keyPortraitSplitRatio);
    final parsed = double.tryParse(raw);
    if (parsed == null) return 0.54;
    return parsed.clamp(0.38, 0.72).toDouble();
  }

  static void setPortraitSplitRatio(String peerId, double ratio) {
    final v = ratio.clamp(0.38, 0.72).toDouble();
    _setPeer(peerId, keyPortraitSplitRatio, v.toStringAsFixed(3));
  }

  /// 本地草稿箱发送历史（最多 30 条，最新在前）
  static List<String> getDraftHistory() {
    try {
      final raw = bind.mainGetLocalOption(key: keyDraftHistory);
      if (raw.trim().isEmpty) return [];
      final decoded = jsonDecode(raw);
      if (decoded is List) {
        return decoded
            .map((e) => e.toString())
            .where((e) => e.trim().isNotEmpty)
            .take(30)
            .toList();
      }
    } catch (_) {}
    return [];
  }

  static List<String> addDraftHistory(String text) {
    final trimmed = text.trim();
    if (trimmed.isEmpty) return getDraftHistory();
    final items = getDraftHistory()..removeWhere((e) => e.trim() == trimmed);
    items.insert(0, text);
    final kept = items.take(30).toList();
    try {
      bind.mainSetLocalOption(key: keyDraftHistory, value: jsonEncode(kept));
    } catch (_) {}
    return kept;
  }

  static List<String> removeDraftHistory(String text) {
    final items = getDraftHistory()..remove(text);
    try {
      bind.mainSetLocalOption(key: keyDraftHistory, value: jsonEncode(items));
    } catch (_) {}
    return items;
  }

  static void clearDraftHistory() {
    try {
      bind.mainSetLocalOption(key: keyDraftHistory, value: '[]');
    } catch (_) {}
  }
}"""),
    ], src)

    # ---------- 8) 触控板支持 expandHeight 填充竖屏下半区 ----------
    edit("flutter/lib/mobile/widgets/chuanyue_touchpad.dart", [
        ("""  final bool floating;

  const ChuanyueVirtualTouchpad({
    Key? key,
    required this.ffi,
    required this.speed,
    required this.onSpeedChanged,
    required this.onCollapse,
    this.floating = false,
  }) : super(key: key);""",
         """  final bool floating;
  final bool expandHeight;

  const ChuanyueVirtualTouchpad({
    Key? key,
    required this.ffi,
    required this.speed,
    required this.onSpeedChanged,
    required this.onCollapse,
    this.floating = false,
    this.expandHeight = false,
  }) : super(key: key);"""),
        ("""    final padHeight = widget.floating
        ? math.min(184.0, math.max(146.0, sz.height * 0.46))
        : math.min(228.0, math.max(168.0, sz.height * 0.27));""",
         """    final double? padHeight = widget.expandHeight
        ? null
        : (widget.floating
            ? math.min(184.0, math.max(146.0, sz.height * 0.46))
            : math.min(228.0, math.max(168.0, sz.height * 0.27)));"""),
    ], src)

    # ---------- 9) 升级可编辑文字草稿箱 chuanyue_text_sender.dart ----------
    text_sender_v24 = r"""import 'package:flutter/material.dart';
import 'package:flutter_hbb/common.dart';
import 'package:flutter_hbb/models/model.dart';
import 'package:flutter_hbb/models/platform_model.dart';

import 'chuanyue_remote_preferences.dart';

const Map<String, String> _kCyTypoHints = {
  '川月': '川岳',
  '穿岳': '川岳',
  '集空间': '极空间',
  '鸡空间': '极空间',
  '铝河金': '铝合金',
  '不锈钢丝': '不锈钢',
  '反种力': '反重力',
  '发板': '发版',
  '拍森': 'Python',
  '派森': 'Python',
  '打动': '打洞',
};

void showChuanyueTextSenderSheet({
  required BuildContext context,
  required FFI ffi,
  required SessionID sessionId,
  required void Function(String keyName) onInputKey,
  required void Function(String keyName, {bool ctrl, bool alt, bool command})
      onSendCombo,
  String initialText = '',
}) {
  showModalBottomSheet<void>(
    context: context,
    isScrollControlled: true,
    backgroundColor: Colors.transparent,
    builder: (ctx) => _ChuanyueTextSenderSheet(
      ffi: ffi,
      sessionId: sessionId,
      onInputKey: onInputKey,
      onSendCombo: onSendCombo,
      initialText: initialText,
    ),
  );
}

class _ChuanyueTextSenderSheet extends StatefulWidget {
  final FFI ffi;
  final SessionID sessionId;
  final void Function(String keyName) onInputKey;
  final void Function(String keyName, {bool ctrl, bool alt, bool command})
      onSendCombo;
  final String initialText;

  const _ChuanyueTextSenderSheet({
    Key? key,
    required this.ffi,
    required this.sessionId,
    required this.onInputKey,
    required this.onSendCombo,
    this.initialText = '',
  }) : super(key: key);

  @override
  State<_ChuanyueTextSenderSheet> createState() =>
      _ChuanyueTextSenderSheetState();
}

class _ChuanyueTextSenderSheetState extends State<_ChuanyueTextSenderSheet> {
  final TextEditingController _controller = TextEditingController();
  final FocusNode _focusNode = FocusNode();
  List<String> _commands = [];
  List<String> _history = [];
  bool _showHistory = false;
  bool _sending = false;

  @override
  void initState() {
    super.initState();
    _commands = ChuanyueRemotePreferences.getQuickCommands();
    _history = ChuanyueRemotePreferences.getDraftHistory();
    if (widget.initialText.isNotEmpty) {
      _controller.text = widget.initialText;
      _controller.selection = TextSelection.fromPosition(
        TextPosition(offset: _controller.text.length),
      );
    }
    _controller.addListener(() {
      if (mounted) setState(() {});
    });
  }

  @override
  void dispose() {
    _controller.dispose();
    _focusNode.dispose();
    super.dispose();
  }

  List<MapEntry<String, String>> _activeTypoHints() {
    final text = _controller.text;
    if (text.isEmpty) return const [];
    final hits = <MapEntry<String, String>>[];
    _kCyTypoHints.forEach((wrong, right) {
      if (text.contains(wrong) && wrong != right) {
        hits.add(MapEntry(wrong, right));
      }
    });
    return hits.take(4).toList();
  }

  Future<void> _sendText({required bool pressEnter}) async {
    final text = _controller.text;
    if (text.trim().isEmpty && !pressEnter) {
      showToast('请先输入文字或点选快捷指令');
      return;
    }
    if (!widget.ffi.ffiModel.keyboard || widget.ffi.ffiModel.viewOnly) {
      showToast('当前会话无键盘输入权限');
      return;
    }
    if (_sending) return;
    setState(() => _sending = true);
    try {
      if (text.isNotEmpty) {
        final lines =
            text.replaceAll('\r\n', '\n').replaceAll('\r', '\n').split('\n');
        for (int i = 0; i < lines.length; i++) {
          if (lines[i].isNotEmpty) {
            await bind.sessionInputString(
              sessionId: widget.sessionId,
              value: lines[i],
            );
          }
          if (i < lines.length - 1) {
            await bind.sessionInputKey(
              sessionId: widget.sessionId,
              name: 'VK_RETURN',
              down: false,
              press: true,
              alt: false,
              ctrl: false,
              shift: true,
              command: false,
            );
            await Future.delayed(const Duration(milliseconds: 25));
          }
        }
        _history = ChuanyueRemotePreferences.addDraftHistory(text);
      }
      if (pressEnter) {
        await Future.delayed(const Duration(milliseconds: 90));
        widget.onInputKey('VK_RETURN');
      }
      _controller.clear();
      showToast(pressEnter ? '已发送并回车' : '已仅发送文字（未回车）');
    } catch (e) {
      showToast('发送失败：$e');
    } finally {
      if (mounted) {
        setState(() => _sending = false);
      }
    }
  }

  Future<void> _openManageCommands() async {
    final addCtrl = TextEditingController();
    await showDialog<void>(
      context: context,
      builder: (dCtx) {
        return StatefulBuilder(
          builder: (dCtx, setDialogState) {
            return AlertDialog(
              backgroundColor: const Color(0xFF1E2430),
              title: const Text(
                '管理快捷指令',
                style: TextStyle(color: Colors.white, fontSize: 16),
              ),
              content: SizedBox(
                width: double.maxFinite,
                child: Column(
                  mainAxisSize: MainAxisSize.min,
                  children: [
                    Row(
                      children: [
                        Expanded(
                          child: TextField(
                            controller: addCtrl,
                            style: const TextStyle(
                                color: Colors.white, fontSize: 13.5),
                            decoration: InputDecoration(
                              hintText: '输入新指令（如：再检查一遍）',
                              hintStyle: const TextStyle(
                                  color: Color(0xFF64748B), fontSize: 12.5),
                              filled: true,
                              fillColor: const Color(0xFF121620),
                              isDense: true,
                              contentPadding: const EdgeInsets.symmetric(
                                  horizontal: 10, vertical: 10),
                              border: OutlineInputBorder(
                                borderRadius: BorderRadius.circular(8),
                                borderSide: BorderSide.none,
                              ),
                            ),
                          ),
                        ),
                        const SizedBox(width: 8),
                        ElevatedButton(
                          style: ElevatedButton.styleFrom(
                            backgroundColor: const Color(0xFF2563EB),
                            foregroundColor: Colors.white,
                            padding: const EdgeInsets.symmetric(
                                horizontal: 12, vertical: 10),
                          ),
                          onPressed: () {
                            final v = addCtrl.text.trim();
                            if (v.isEmpty) return;
                            if (!_commands.contains(v)) {
                              _commands.add(v);
                              ChuanyueRemotePreferences.setQuickCommands(
                                  _commands);
                              setDialogState(() {});
                              setState(() {});
                            }
                            addCtrl.clear();
                          },
                          child: const Text('添加'),
                        ),
                      ],
                    ),
                    const SizedBox(height: 10),
                    ConstrainedBox(
                      constraints: const BoxConstraints(maxHeight: 220),
                      child: ListView.builder(
                        shrinkWrap: true,
                        itemCount: _commands.length,
                        itemBuilder: (_, idx) {
                          final item = _commands[idx];
                          return ListTile(
                            dense: true,
                            contentPadding: EdgeInsets.zero,
                            title: Text(
                              item,
                              style: const TextStyle(
                                  color: Color(0xFFE2E8F0), fontSize: 13),
                            ),
                            trailing: IconButton(
                              icon: const Icon(Icons.delete_outline,
                                  color: Color(0xFFF87171), size: 18),
                              onPressed: () {
                                _commands.removeAt(idx);
                                ChuanyueRemotePreferences.setQuickCommands(
                                    _commands);
                                setDialogState(() {});
                                setState(() {});
                              },
                            ),
                          );
                        },
                      ),
                    ),
                  ],
                ),
              ),
              actions: [
                TextButton(
                  onPressed: () {
                    final defaults =
                        ChuanyueRemotePreferences.resetQuickCommands();
                    setDialogState(() => _commands = defaults);
                    setState(() => _commands = defaults);
                  },
                  child: const Text('恢复默认'),
                ),
                ElevatedButton(
                  onPressed: () => Navigator.of(dCtx).pop(),
                  child: const Text('完成'),
                ),
              ],
            );
          },
        );
      },
    );
    addCtrl.dispose();
  }

  void _fillText(String val) {
    _controller.text = val;
    _controller.selection = TextSelection.fromPosition(
      TextPosition(offset: _controller.text.length),
    );
    _focusNode.requestFocus();
  }

  Widget _miniChip(String label, VoidCallback onTap) {
    return ActionChip(
      backgroundColor: const Color(0xFF252C3B),
      side: const BorderSide(color: Color(0xFF394256), width: 0.7),
      visualDensity: VisualDensity.compact,
      label: Text(
        label,
        style: const TextStyle(color: Color(0xFFE2E8F0), fontSize: 11.5),
      ),
      onPressed: onTap,
    );
  }

  @override
  Widget build(BuildContext context) {
    final bottomInset = MediaQuery.of(context).viewInsets.bottom;
    final typoHints = _activeTypoHints();
    return Padding(
      padding: EdgeInsets.only(bottom: bottomInset),
      child: SafeArea(
        top: false,
        child: Container(
          decoration: const BoxDecoration(
            color: Color(0xFF171B24),
            borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
            border: Border(
              top: BorderSide(color: Color(0x28FFFFFF), width: 0.8),
            ),
          ),
          padding: const EdgeInsets.fromLTRB(16, 10, 16, 14),
          child: SingleChildScrollView(
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Center(
                  child: Container(
                    width: 38,
                    height: 4,
                    margin: const EdgeInsets.only(bottom: 10),
                    decoration: BoxDecoration(
                      color: const Color(0xFF475569),
                      borderRadius: BorderRadius.circular(2),
                    ),
                  ),
                ),
                Row(
                  children: [
                    const Icon(Icons.auto_awesome_rounded,
                        size: 18, color: Color(0xFF60A5FA)),
                    const SizedBox(width: 6),
                    const Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            '文字草稿箱与语音输入',
                            style: TextStyle(
                              color: Colors.white,
                              fontSize: 15,
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                          Text(
                            '点输入法话筒即可语音转文字（零额外录音权限）',
                            style: TextStyle(
                              color: Color(0xFF94A3B8),
                              fontSize: 11,
                            ),
                          ),
                        ],
                      ),
                    ),
                    TextButton.icon(
                      onPressed: () =>
                          setState(() => _showHistory = !_showHistory),
                      icon: Icon(
                        _showHistory
                            ? Icons.history_toggle_off_rounded
                            : Icons.history_rounded,
                        size: 16,
                      ),
                      label: Text('历史(${_history.length})',
                          style: const TextStyle(fontSize: 12)),
                      style: TextButton.styleFrom(
                        foregroundColor: _showHistory
                            ? const Color(0xFF60A5FA)
                            : const Color(0xFFCBD5E1),
                        padding: const EdgeInsets.symmetric(horizontal: 6),
                      ),
                    ),
                    TextButton.icon(
                      onPressed: _openManageCommands,
                      icon: const Icon(Icons.edit_note_rounded, size: 17),
                      label: const Text('指令', style: TextStyle(fontSize: 12)),
                      style: TextButton.styleFrom(
                        foregroundColor: const Color(0xFF93C5FD),
                        padding: const EdgeInsets.symmetric(horizontal: 6),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 8),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: _commands.map((cmd) {
                    return GestureDetector(
                      onLongPress: () {
                        setState(() {
                          _commands.remove(cmd);
                          ChuanyueRemotePreferences.setQuickCommands(_commands);
                        });
                        showToast('已删除指令：$cmd');
                      },
                      child: ActionChip(
                        backgroundColor: const Color(0xFF232B3B),
                        side: const BorderSide(
                            color: Color(0xFF334155), width: 0.8),
                        visualDensity: VisualDensity.compact,
                        label: Text(
                          cmd,
                          style: const TextStyle(
                            color: Color(0xFFE2E8F0),
                            fontSize: 12,
                          ),
                        ),
                        onPressed: () => _fillText(cmd),
                      ),
                    );
                  }).toList(),
                ),
                if (_showHistory) ...[
                  const SizedBox(height: 8),
                  Container(
                    constraints: const BoxConstraints(maxHeight: 150),
                    padding: const EdgeInsets.all(8),
                    decoration: BoxDecoration(
                      color: const Color(0xFF10141E),
                      borderRadius: BorderRadius.circular(10),
                      border: Border.all(color: const Color(0xFF2A3447)),
                    ),
                    child: _history.isEmpty
                        ? const Padding(
                            padding: EdgeInsets.symmetric(vertical: 12),
                            child: Text(
                              '暂无草稿发送记录（自动保留最近 30 条）',
                              textAlign: TextAlign.center,
                              style: TextStyle(
                                  color: Color(0xFF64748B), fontSize: 12),
                            ),
                          )
                        : Column(
                            mainAxisSize: MainAxisSize.min,
                            children: [
                              Row(
                                children: [
                                  const Text('最近发送草稿（点按回填编辑）',
                                      style: TextStyle(
                                          color: Color(0xFF94A3B8),
                                          fontSize: 11)),
                                  const Spacer(),
                                  InkWell(
                                    onTap: () {
                                      ChuanyueRemotePreferences
                                          .clearDraftHistory();
                                      setState(() => _history = []);
                                    },
                                    child: const Text('清空',
                                        style: TextStyle(
                                            color: Color(0xFFF87171),
                                            fontSize: 11.5)),
                                  ),
                                ],
                              ),
                              const SizedBox(height: 4),
                              Flexible(
                                child: ListView.builder(
                                  shrinkWrap: true,
                                  itemCount: _history.length,
                                  itemBuilder: (_, i) {
                                    final item = _history[i];
                                    return InkWell(
                                      onTap: () {
                                        _fillText(item);
                                        setState(() => _showHistory = false);
                                      },
                                      child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                            vertical: 5),
                                        child: Row(
                                          children: [
                                            Expanded(
                                              child: Text(
                                                item.replaceAll('\n', ' ↵ '),
                                                maxLines: 1,
                                                overflow: TextOverflow.ellipsis,
                                                style: const TextStyle(
                                                  color: Color(0xFFE2E8F0),
                                                  fontSize: 12,
                                                ),
                                              ),
                                            ),
                                            InkWell(
                                              onTap: () {
                                                setState(() {
                                                  _history =
                                                      ChuanyueRemotePreferences
                                                          .removeDraftHistory(
                                                              item);
                                                });
                                              },
                                              child: const Padding(
                                                padding: EdgeInsets.only(
                                                    left: 8, right: 2),
                                                child: Icon(
                                                  Icons.close_rounded,
                                                  size: 14,
                                                  color: Color(0xFF64748B),
                                                ),
                                              ),
                                            ),
                                          ],
                                        ),
                                      ),
                                    );
                                  },
                                ),
                              ),
                            ],
                          ),
                  ),
                ],
                const SizedBox(height: 10),
                TextField(
                  controller: _controller,
                  focusNode: _focusNode,
                  autofocus: true,
                  minLines: 2,
                  maxLines: 4,
                  textInputAction: TextInputAction.newline,
                  style: const TextStyle(color: Colors.white, fontSize: 14),
                  decoration: InputDecoration(
                    hintText: '在此编辑要发送的文字或指令，确认无误再发送…',
                    hintStyle: const TextStyle(
                        color: Color(0xFF64748B), fontSize: 12.5),
                    filled: true,
                    fillColor: const Color(0xFF0F131B),
                    contentPadding: const EdgeInsets.all(12),
                    border: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide: const BorderSide(
                          color: Color(0xFF334155), width: 0.8),
                    ),
                    enabledBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide: const BorderSide(
                          color: Color(0xFF334155), width: 0.8),
                    ),
                    focusedBorder: OutlineInputBorder(
                      borderRadius: BorderRadius.circular(12),
                      borderSide: const BorderSide(
                          color: Color(0xFF3B82F6), width: 1.2),
                    ),
                  ),
                ),
                if (typoHints.isNotEmpty) ...[
                  const SizedBox(height: 6),
                  Wrap(
                    spacing: 6,
                    runSpacing: 4,
                    crossAxisAlignment: WrapCrossAlignment.center,
                    children: [
                      const Text(
                        '纠错建议：',
                        style:
                            TextStyle(color: Color(0xFFFBBF24), fontSize: 11),
                      ),
                      for (final h in typoHints)
                        ActionChip(
                          backgroundColor: const Color(0xFF2B2413),
                          side: const BorderSide(
                              color: Color(0xFF78350F), width: 0.8),
                          visualDensity: VisualDensity.compact,
                          label: Text(
                            '${h.key} → ${h.value}',
                            style: const TextStyle(
                                color: Color(0xFFFDE68A), fontSize: 11.5),
                          ),
                          onPressed: () {
                            final next =
                                _controller.text.replaceAll(h.key, h.value);
                            _fillText(next);
                          },
                        ),
                    ],
                  ),
                ],
                const SizedBox(height: 10),
                Row(
                  children: [
                    Expanded(
                      flex: 3,
                      child: ElevatedButton.icon(
                        onPressed: _sending
                            ? null
                            : () => _sendText(pressEnter: false),
                        icon: const Icon(Icons.send_outlined, size: 15),
                        label: const Text('仅发文字',
                            style: TextStyle(fontSize: 13)),
                        style: ElevatedButton.styleFrom(
                          backgroundColor: const Color(0xFF2563EB),
                          foregroundColor: Colors.white,
                          padding: const EdgeInsets.symmetric(vertical: 11),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Expanded(
                      flex: 2,
                      child: OutlinedButton(
                        onPressed: _sending
                            ? null
                            : () => widget.onInputKey('VK_RETURN'),
                        style: OutlinedButton.styleFrom(
                          foregroundColor: const Color(0xFFE2E8F0),
                          side: const BorderSide(color: Color(0xFF475569)),
                          padding: const EdgeInsets.symmetric(vertical: 11),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                        child: const Text('仅发回车',
                            style: TextStyle(fontSize: 13)),
                      ),
                    ),
                    const SizedBox(width: 8),
                    Expanded(
                      flex: 3,
                      child: OutlinedButton.icon(
                        onPressed: _sending
                            ? null
                            : () => _sendText(pressEnter: true),
                        icon: const Icon(Icons.keyboard_return_rounded,
                            size: 15),
                        label: const Text('发送并回车',
                            style: TextStyle(fontSize: 12.5)),
                        style: OutlinedButton.styleFrom(
                          foregroundColor: const Color(0xFF93C5FD),
                          side: const BorderSide(color: Color(0xFF3B82F6)),
                          padding: const EdgeInsets.symmetric(vertical: 11),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(10),
                          ),
                        ),
                      ),
                    ),
                  ],
                ),
                const SizedBox(height: 8),
                Wrap(
                  spacing: 6,
                  runSpacing: 4,
                  children: [
                    _miniChip('Ctrl+V 粘贴',
                        () => widget.onSendCombo('VK_V', ctrl: true)),
                    _miniChip('Ctrl+C 中断',
                        () => widget.onSendCombo('VK_C', ctrl: true)),
                    _miniChip('全选 Ctrl+A',
                        () => widget.onSendCombo('VK_A', ctrl: true)),
                    _miniChip('Esc', () => widget.onInputKey('VK_ESCAPE')),
                  ],
                ),
              ],
            ),
          ),
        ),
      ),
    );
  }
}
"""
    _write_if_changed("flutter/lib/mobile/widgets/chuanyue_text_sender.dart", text_sender_v24)

    # ---------- 10) 手机端操作抽屉新增「一键脱敏排障报告」 ----------
    edit("flutter/lib/mobile/widgets/chuanyue_mobile_remote_ui.dart", [
        ("import 'chuanyue_remote_preferences.dart';",
         "import 'package:flutter_hbb/common/shared_state.dart';\nimport 'package:flutter_hbb/common/widgets/chuanyue_diag_report.dart';\nimport 'chuanyue_remote_preferences.dart';"),
        ("""                      listTile(
                        icon: Icons.apps_rounded,
                        title: '文件传输 / 音频 / 更多功能',
                        onTap: onOpenMoreActions,
                      ),""",
         """                      listTile(
                        icon: Icons.apps_rounded,
                        title: '文件传输 / 音频 / 更多功能',
                        onTap: onOpenMoreActions,
                      ),
                      const Divider(height: 1, color: Color(0xFF333946)),
                      listTile(
                        icon: Icons.fact_check_outlined,
                        iconColor: const Color(0xFF93C5FD),
                        title: '一键脱敏排障报告',
                        onTap: () {
                          String connDesc = '';
                          final tag = ConnectionTypeState.tag(peerId);
                          if (Get.isRegistered<ConnectionType>(tag: tag)) {
                            final ct = ConnectionTypeState.find(peerId);
                            connDesc = '${ct.direct.value} / ${ct.stream_type.value}';
                          }
                          showChuanyueDiagReportDialog(
                            context,
                            activePeerId: peerId,
                            connLabel: connDesc,
                          );
                        },
                      ),"""),
    ], src)

    # ---------- 11) 手机远控页：竖屏可拖拽上下分屏 + 键盘防遮挡 + 切后台防卡键 + 分享直传 ----------
    edit("flutter/lib/mobile/pages/remote_page.dart", [
        ("import '../widgets/chuanyue_touchpad.dart';",
         "import 'dart:io';\nimport '../widgets/chuanyue_share_receiver.dart';\nimport '../widgets/chuanyue_touchpad.dart';"),
        ("  bool? _cyForceLandscape;",
         """  bool? _cyForceLandscape;
  double _cyPortraitSplitRatio = 0.54;
  double _cyLastCanvasHeight = 0;
  Timer? _cyResizeFitTimer;
  int _cyShareJobSeq = 920000;
  final Map<int, String> _cyShareJobPaths = {};
  final Map<int, String> _cyShareJobNames = {};
  final Set<int> _cyShareFallbackRetried = {};
  bool _cyShareConsumed = false;"""),
        ("""    if (gFFI.ffiModel.pi.isSet.value) {
      _initWaylandKeyboardGateIfNeeded();
    }""",
         """    gFFI.onDropFileEvent = _cyHandleShareFileEvent;
    if (gFFI.ffiModel.pi.isSet.value) {
      _initWaylandKeyboardGateIfNeeded();
      WidgetsBinding.instance.addPostFrameCallback((_) => _cyFlushPendingShare());
    }"""),
        ("""    _timer?.cancel();
    _iosKeyboardWorkaroundTimer?.cancel();""",
         """    _cyReleaseStuckInputs();
    _cyResizeFitTimer?.cancel();
    gFFI.onDropFileEvent = null;
    _timer?.cancel();
    _iosKeyboardWorkaroundTimer?.cancel();"""),
        ("""  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      trySyncClipboard();
    }
  }""",
         """  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      trySyncClipboard();
    } else {
      _cyReleaseStuckInputs();
    }
  }"""),
        ("""      if (mounted) {
        if (!_cyInitialFitDone) {
          _cyInitialFitDone = true;
          WidgetsBinding.instance.addPostFrameCallback((_) => _cyApplyAdaptiveFit());
        }""",
         """      if (mounted) {
        if (!_cyInitialFitDone) {
          _cyInitialFitDone = true;
          WidgetsBinding.instance.addPostFrameCallback((_) {
            _cyApplyAdaptiveFit();
            _cyFlushPendingShare();
          });
        }"""),
        ("""                              return Container(
                                color: MyTheme.canvasColor,
                                child: Stack(
                                  children: [
                                    Positioned.fill(child: canvasChild),
                                    if (showControls &&
                                        orientation == Orientation.portrait &&
                                        _cyTouchpadVisible &&
                                        !gFFI.ffiModel.isPeerAndroid)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        bottom: 58 +
                                            MediaQuery.of(context)
                                                .padding
                                                .bottom,
                                        child: ChuanyueVirtualTouchpad(
                                          ffi: gFFI,
                                          speed: _cyTouchpadSpeed,
                                          onSpeedChanged:
                                              _cySetTouchpadSpeed,
                                          onCollapse: () =>
                                              _cySetTouchpadVisible(false),
                                        ),
                                      ),
                                    if (showControls &&
                                        orientation == Orientation.portrait)
                                      Positioned(
                                        left: 0,
                                        right: 0,
                                        bottom: 0,
                                        child: ChuanyuePortraitBottomBar(
                                          ffi: gFFI,
                                          touchpadVisible: _cyTouchpadVisible,
                                          onOpenTextSender:
                                              _openChuanyueTextSender,
                                          onToggleTouchpad: () =>
                                              _cySetTouchpadVisible(
                                                  !_cyTouchpadVisible),
                                          onShowDesktop: () => _cySendCombo(
                                              'VK_D',
                                              command: true),
                                          onOpenKeyboard: openKeyboard,
                                          onOpenDrawer: _openChuanyueSheet,
                                        ),
                                      ),""",
         """                              final p2pBadge = Obx(() {
                                final tag = ConnectionTypeState.tag(widget.id);
                                if (!Get.isRegistered<ConnectionType>(tag: tag)) {
                                  return const SizedBox.shrink();
                                }
                                final ct = ConnectionTypeState.find(widget.id);
                                if (ct.direct.value == kInvalidValueStr) {
                                  return const SizedBox.shrink();
                                }
                                final isDirect = ct.direct.value == ConnectionType.strDirect;
                                final st = ct.stream_type.value;
                                final badgeText = isDirect
                                    ? (st.startsWith('WebRTC')
                                        ? 'P2P·ICE'
                                        : (st == 'UDP' || st == 'IPv6'
                                            ? 'P2P·$st'
                                            : '直连·${st.isEmpty ? 'TCP' : st}'))
                                    : (_cyRetryingDirect ? '中继·重连中' : '中继·重试直连');
                                return Material(
                                  color: Colors.transparent,
                                  child: InkWell(
                                    onTap: (isDirect || _cyRetryingDirect)
                                        ? null
                                        : () async {
                                            setState(() {
                                              _cyRetryingDirect = true;
                                            });
                                            try {
                                              final status = await bind
                                                  .sessionPrepareRetryDirect(
                                                      sessionId: sessionId);
                                              if (status == 'proxy') {
                                                showToast('当前代理设置限制直连，请检查代理配置');
                                                return;
                                              }
                                              if (status == 'ws') {
                                                showToast('当前使用 WebSocket 传输，直连受限');
                                                return;
                                              }
                                              if (status == 'connecting') {
                                                showToast('正在重连中，请稍候...');
                                                return;
                                              }
                                              if (status == 'not_found') {
                                                showToast('当前会话已关闭，请重新连接');
                                                return;
                                              }
                                              if (status == 'ok_cleared') {
                                                showToast('已解除强制中继锁定，正在重试直连...');
                                              }
                                              gFFI.ffiModel.waitForFirstImage.value = true;
                                              gFFI.ffiModel.reconnect(
                                                  gFFI.dialogManager, sessionId, false);
                                            } catch (e) {
                                              showToast('重试直连失败：$e');
                                            } finally {
                                              Future.delayed(const Duration(milliseconds: 800), () {
                                                if (mounted) {
                                                  setState(() {
                                                    _cyRetryingDirect = false;
                                                  });
                                                }
                                              });
                                            }
                                          },
                                    borderRadius: BorderRadius.circular(999),
                                    child: Container(
                                      padding: const EdgeInsets.symmetric(
                                          horizontal: 9, vertical: 4),
                                      decoration: BoxDecoration(
                                        color: const Color(0xCC0F172A),
                                        borderRadius: BorderRadius.circular(999),
                                        border: Border.all(
                                          color: isDirect
                                              ? const Color(0x8810B981)
                                              : const Color(0x88EF4444),
                                        ),
                                      ),
                                      child: Row(
                                        mainAxisSize: MainAxisSize.min,
                                        children: [
                                          Container(
                                            width: 7,
                                            height: 7,
                                            decoration: BoxDecoration(
                                              color: isDirect
                                                  ? const Color(0xFF10B981)
                                                  : const Color(0xFFEF4444),
                                              shape: BoxShape.circle,
                                            ),
                                          ),
                                          const SizedBox(width: 5),
                                          Text(
                                            badgeText,
                                            style: const TextStyle(
                                              color: Colors.white,
                                              fontSize: 11,
                                              fontWeight: FontWeight.w500,
                                            ),
                                          ),
                                        ],
                                      ),
                                    ),
                                  ),
                                );
                              });

                              final readyForSplit = !_showGestureHelp &&
                                  gFFI.ffiModel.pi.isSet.isTrue &&
                                  gFFI.ffiModel.waitForFirstImage.isFalse;
                              if (orientation == Orientation.portrait && readyForSplit) {
                                final mq = MediaQuery.of(context);
                                final topPad = mq.padding.top;
                                final botPad = mq.padding.bottom;
                                final showPad = !keyboardActive &&
                                    _cyTouchpadVisible &&
                                    !gFFI.ffiModel.isPeerAndroid;
                                return Container(
                                  color: MyTheme.canvasColor,
                                  child: LayoutBuilder(
                                    builder: (ctx2, cons) {
                                      final totalH = cons.maxHeight;
                                      final barH = 58.0 + botPad;
                                      final handleH = 18.0;
                                      final usableH = math.max(
                                          120.0, totalH - topPad - barH - handleH);
                                      final padH = math.max(
                                          130.0,
                                          usableH * (1.0 - _cyPortraitSplitRatio));
                                      Widget buildUpperCanvas() {
                                        return LayoutBuilder(
                                          builder: (ctx3, upCons) {
                                            final curH = upCons.maxHeight;
                                            if ((curH - _cyLastCanvasHeight).abs() > 24.0) {
                                              _cyLastCanvasHeight = curH;
                                              _cyResizeFitTimer?.cancel();
                                              _cyResizeFitTimer = Timer(
                                                const Duration(milliseconds: 180),
                                                () {
                                                  if (mounted) _cyApplyAdaptiveFit();
                                                },
                                              );
                                            }
                                            return MediaQuery(
                                              data: mq.copyWith(
                                                size: Size(upCons.maxWidth, upCons.maxHeight),
                                                padding: EdgeInsets.zero,
                                                viewInsets: EdgeInsets.zero,
                                              ),
                                              child: Stack(
                                                children: [
                                                  Positioned.fill(child: canvasChild),
                                                  Positioned(
                                                    top: 6,
                                                    left: 10,
                                                    child: p2pBadge,
                                                  ),
                                                ],
                                              ),
                                            );
                                          },
                                        );
                                      }

                                      return Column(
                                        children: [
                                          SizedBox(height: topPad),
                                          Expanded(child: buildUpperCanvas()),
                                          if (keyboardActive) ...[
                                            ChuanyueCompactKeyboardBar(
                                              onHideKeyboard: _cyCloseKeyboard,
                                              onInputKey: (k) => inputModel.inputKey(k),
                                              onSendCombo: _cySendCombo,
                                            ),
                                            SizedBox(height: bottomInset),
                                          ] else ...[
                                            if (showPad) ...[
                                              GestureDetector(
                                                behavior: HitTestBehavior.opaque,
                                                onDoubleTap: () {
                                                  setState(() => _cyPortraitSplitRatio = 0.54);
                                                  ChuanyueRemotePreferences.setPortraitSplitRatio(widget.id, 0.54);
                                                },
                                                onVerticalDragUpdate: (d) {
                                                  final deltaRatio = d.delta.dy / math.max(1.0, usableH);
                                                  setState(() {
                                                    _cyPortraitSplitRatio =
                                                        (_cyPortraitSplitRatio + deltaRatio)
                                                            .clamp(0.38, 0.72)
                                                            .toDouble();
                                                  });
                                                },
                                                onVerticalDragEnd: (_) {
                                                  ChuanyueRemotePreferences.setPortraitSplitRatio(
                                                      widget.id, _cyPortraitSplitRatio);
                                                },
                                                child: Container(
                                                  height: handleH,
                                                  color: const Color(0xFF0E121B),
                                                  alignment: Alignment.center,
                                                  child: Container(
                                                    width: 44,
                                                    height: 4,
                                                    decoration: BoxDecoration(
                                                      color: const Color(0xFF475569),
                                                      borderRadius: BorderRadius.circular(2),
                                                    ),
                                                  ),
                                                ),
                                              ),
                                              SizedBox(
                                                height: padH,
                                                child: ChuanyueVirtualTouchpad(
                                                  ffi: gFFI,
                                                  speed: _cyTouchpadSpeed,
                                                  expandHeight: true,
                                                  onSpeedChanged: _cySetTouchpadSpeed,
                                                  onCollapse: () => _cySetTouchpadVisible(false),
                                                ),
                                              ),
                                            ],
                                            ChuanyuePortraitBottomBar(
                                              ffi: gFFI,
                                              touchpadVisible: _cyTouchpadVisible,
                                              onOpenTextSender: _openChuanyueTextSender,
                                              onToggleTouchpad: () =>
                                                  _cySetTouchpadVisible(!_cyTouchpadVisible),
                                              onShowDesktop: () =>
                                                  _cySendCombo('VK_D', command: true),
                                              onOpenKeyboard: openKeyboard,
                                              onOpenDrawer: _openChuanyueSheet,
                                            ),
                                          ],
                                        ],
                                      );
                                    },
                                  ),
                                );
                              }

                              return Container(
                                color: MyTheme.canvasColor,
                                child: Stack(
                                  children: [
                                    Positioned.fill(child: canvasChild),"""),
        ("""    final padSpeed = ChuanyueRemotePreferences.getTouchpadSpeed(widget.id);
    final savedTouch = ChuanyueRemotePreferences.getTouchMode(widget.id);""",
         """    final padSpeed = ChuanyueRemotePreferences.getTouchpadSpeed(widget.id);
    final splitRatio = ChuanyueRemotePreferences.getPortraitSplitRatio(widget.id);
    final savedTouch = ChuanyueRemotePreferences.getTouchMode(widget.id);"""),
        ("""      _cyTouchpadSpeed = padSpeed;
    });
  }""",
         """      _cyTouchpadSpeed = padSpeed;
      _cyPortraitSplitRatio = splitRatio;
    });
  }

  void _cyReleaseStuckInputs() {
    for (final k in const ['VK_CONTROL', 'VK_SHIFT', 'VK_MENU', 'VK_LWIN']) {
      try {
        bind.sessionInputKey(
          sessionId: sessionId,
          name: k,
          down: false,
          press: false,
          alt: false,
          ctrl: false,
          shift: false,
          command: false,
        );
      } catch (_) {}
    }
    try {
      inputModel.resetModifiers();
    } catch (_) {}
    try {
      inputModel.tapUp(MouseButtons.left);
    } catch (_) {}
  }

  void _cyFlushPendingShare() {
    if (_cyShareConsumed || !mounted || gFFI.ffiModel.pi.isSet.isFalse) return;
    final task = ChuanyueShareQueue.takeForPeer(widget.id);
    if (task == null) return;
    _cyShareConsumed = true;
    if (task.filePaths.isNotEmpty) {
      for (final p in task.filePaths) {
        final name = p.split(RegExp(r'[/\\\\]')).last;
        final jobId = _cyShareJobSeq++;
        _cyShareJobPaths[jobId] = p;
        _cyShareJobNames[jobId] = name;
        bind.sessionSendFiles(
          sessionId: sessionId,
          actId: jobId,
          path: p,
          to: '__CHUANYUE_RECEIVED__/$name',
          fileNum: 0,
          includeHidden: false,
          isRemote: false,
          isDir: false,
        );
      }
      showToast('正在发送 ${task.filePaths.length} 个文件到远程桌面「川岳接收文件」...');
    } else if (task.openTextSender && task.text.trim().isNotEmpty) {
      Future.delayed(const Duration(milliseconds: 350), () {
        if (!mounted) return;
        showChuanyueTextSenderSheet(
          context: context,
          ffi: gFFI,
          sessionId: sessionId,
          onInputKey: (k) => inputModel.inputKey(k),
          onSendCombo: _cySendCombo,
          initialText: task.text,
        );
      });
    }
  }

  void _cyHandleShareFileEvent(String name, Map<String, dynamic> evt) {
    final jobId = int.tryParse((evt['id'] ?? '').toString());
    if (jobId == null) return;
    final fname = _cyShareJobNames[jobId] ?? '文件';
    final srcPath = _cyShareJobPaths[jobId];
    if (name == 'job_done') {
      _cyShareJobNames.remove(jobId);
      _cyShareJobPaths.remove(jobId);
      _cyShareFallbackRetried.remove(jobId);
      if (srcPath != null) {
        ChuanyueShareQueue.cleanupTempFiles([srcPath]);
      }
      showToast('已发送「$fname」到远程电脑桌面');
    } else if (name == 'job_error') {
      final err = (evt['err'] ?? '').toString();
      if (srcPath != null &&
          !_cyShareFallbackRetried.contains(jobId) &&
          (err.contains('__CHUANYUE_RECEIVED__') ||
              err.contains('No such file') ||
              err.contains('系统找不到指定'))) {
        _cyShareFallbackRetried.add(jobId);
        bind.sessionSendFiles(
          sessionId: sessionId,
          actId: jobId,
          path: srcPath,
          to: '__CHUANYUE_DESKTOP__/$fname',
          fileNum: 0,
          includeHidden: false,
          isRemote: false,
          isDir: false,
        );
        return;
      }
      _cyShareJobNames.remove(jobId);
      _cyShareJobPaths.remove(jobId);
      _cyShareFallbackRetried.remove(jobId);
      if (srcPath != null) {
        ChuanyueShareQueue.cleanupTempFiles([srcPath]);
      }
      showToast('分享发送失败（$fname）：$err');
    }
  }"""),
        ("""  Future<void> _cyDisconnectAndExit() async {
    _cyCloseKeyboard();
    await SystemChrome.setPreferredOrientations([]);
    closeConnection();
  }""",
         """  Future<void> _cyDisconnectAndExit() async {
    _cyReleaseStuckInputs();
    _cyCloseKeyboard();
    await SystemChrome.setPreferredOrientations([]);
    closeConnection();
  }"""),
    ], src)

    # ---------- 12) 桌面端防卡键（失焦/切后台释放修饰键） ----------
    edit("flutter/lib/desktop/pages/remote_page.dart", [
        ("""    if (state == AppLifecycleState.resumed) {
      _syncMacOSKeyboardGrab(reassert: true);
    } else if (_macOSInputActive) {""",
         """    if (state != AppLifecycleState.resumed) {
      _cyReleaseDesktopModifiers();
    }
    if (state == AppLifecycleState.resumed) {
      _syncMacOSKeyboardGrab(reassert: true);
    } else if (_macOSInputActive) {"""),
        ("""    // The cursor will be re-hidden and re-centered when window regains focus.
    if (_ffi.inputModel.relativeMouseMode.value) {
      _ffi.inputModel.onWindowBlur();
    }
  }""",
         """    // The cursor will be re-hidden and re-centered when window regains focus.
    _cyReleaseDesktopModifiers();
    if (_ffi.inputModel.relativeMouseMode.value) {
      _ffi.inputModel.onWindowBlur();
    }
  }

  void _cyReleaseDesktopModifiers() {
    for (final k in const ['VK_CONTROL', 'VK_SHIFT', 'VK_MENU', 'VK_LWIN']) {
      try {
        bind.sessionInputKey(
          sessionId: sessionId,
          name: k,
          down: false,
          press: false,
          alt: false,
          ctrl: false,
          shift: false,
          command: false,
        );
      } catch (_) {}
    }
    try {
      _ffi.inputModel.resetModifiers();
    } catch (_) {}
  }"""),
    ], src, single_match=True)

    # ---------- 13) 被控端 Rust 防卡键兜底（input_service.rs + connection.rs） ----------
    edit("src/server/input_service.rs", [
        ("""fn fix_key_down_timeout(force: bool) {""",
         """pub fn release_all_keys_on_disconnect() {
    fix_key_down_timeout(true);
}

fn fix_key_down_timeout(force: bool) {"""),
    ], src)

    edit("src/server/connection.rs", [
        ("""        #[cfg(not(any(target_os = "android", target_os = "ios")))]
        self.release_pressed_modifiers();""",
         """        #[cfg(not(any(target_os = "android", target_os = "ios")))]
        {
            self.release_pressed_modifiers();
            super::input_service::release_all_keys_on_disconnect();
        }"""),
    ], src)

    # ---------- 14) 被控端 CM 支持 __CHUANYUE_RECEIVED__/ 自动建文件夹与 _1 防覆盖 ----------
    edit("src/ui_cm_interface.rs", [
        ("""fn resolve_chuanyue_desktop_path(path: String) -> String {
    const PREFIX_SLASH: &str = "__CHUANYUE_DESKTOP__/";
    const PREFIX_BACKSLASH: &str = "__CHUANYUE_DESKTOP__\\\\";
    let rel = if let Some(rest) = path.strip_prefix(PREFIX_SLASH) {
        rest
    } else if let Some(rest) = path.strip_prefix(PREFIX_BACKSLASH) {
        rest
    } else {
        return path;
    };
    let mut dst = hbb_common::directories_next::UserDirs::new()
        .and_then(|u| u.desktop_dir().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| {
            let home = std::env::var_os("USERPROFILE")
                .or_else(|| std::env::var_os("HOME"))
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("."));
            home.join("Desktop")
        });
    for part in rel.split(['/', '\\\\']) {
        if !part.is_empty() && part != "." && part != ".." {
            dst.push(part);
        }
    }
    dst.to_string_lossy().into_owned()
}""",
         """fn resolve_chuanyue_desktop_path(path: String) -> String {
    const DESKTOP_SLASH: &str = "__CHUANYUE_DESKTOP__/";
    const DESKTOP_BACKSLASH: &str = "__CHUANYUE_DESKTOP__\\\\";
    const RECV_SLASH: &str = "__CHUANYUE_RECEIVED__/";
    const RECV_BACKSLASH: &str = "__CHUANYUE_RECEIVED__\\\\";

    let (is_received, rel) = if let Some(rest) = path.strip_prefix(RECV_SLASH) {
        (true, rest)
    } else if let Some(rest) = path.strip_prefix(RECV_BACKSLASH) {
        (true, rest)
    } else if let Some(rest) = path.strip_prefix(DESKTOP_SLASH) {
        (false, rest)
    } else if let Some(rest) = path.strip_prefix(DESKTOP_BACKSLASH) {
        (false, rest)
    } else {
        return path;
    };

    let mut dst = hbb_common::directories_next::UserDirs::new()
        .and_then(|u| u.desktop_dir().map(|d| d.to_path_buf()))
        .unwrap_or_else(|| {
            let home = std::env::var_os("USERPROFILE")
                .or_else(|| std::env::var_os("HOME"))
                .map(PathBuf::from)
                .unwrap_or_else(|| PathBuf::from("."));
            home.join("Desktop")
        });

    if is_received {
        dst.push("川岳接收文件");
        let _ = std::fs::create_dir_all(&dst);
    }

    for part in rel.split(['/', '\\\\']) {
        if !part.is_empty() && part != "." && part != ".." {
            dst.push(part);
        }
    }

    if is_received && dst.exists() {
        let parent = dst.parent().map(|p| p.to_path_buf()).unwrap_or_default();
        let stem = dst
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("file")
            .to_string();
        let ext = dst
            .extension()
            .and_then(|s| s.to_str())
            .map(|s| format!(".{}", s))
            .unwrap_or_default();
        for idx in 1..=999 {
            let candidate = parent.join(format!("{}_{}{}", stem, idx, ext));
            if !candidate.exists() {
                dst = candidate;
                break;
            }
        }
    }

    dst.to_string_lossy().into_owned()
}"""),
    ], src)

    # ---------- 15) Android 零权限「分享 → 川岳远程」（ACTION_SEND / ACTION_SEND_MULTIPLE） ----------
    if android_controller_only:
        edit("flutter/android/app/src/main/AndroidManifest.xml", [
            ("""            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <category android:name="android.intent.category.BROWSABLE" />
                <data android:scheme="chuanyueremote" />
            </intent-filter>
        </activity>""",
             """            <intent-filter>
                <action android:name="android.intent.action.VIEW" />
                <category android:name="android.intent.category.DEFAULT" />
                <category android:name="android.intent.category.BROWSABLE" />
                <data android:scheme="chuanyueremote" />
            </intent-filter>

            <intent-filter>
                <action android:name="android.intent.action.SEND" />
                <category android:name="android.intent.category.DEFAULT" />
                <data android:mimeType="image/*" />
                <data android:mimeType="video/*" />
                <data android:mimeType="application/*" />
                <data android:mimeType="text/*" />
            </intent-filter>

            <intent-filter>
                <action android:name="android.intent.action.SEND_MULTIPLE" />
                <category android:name="android.intent.category.DEFAULT" />
                <data android:mimeType="image/*" />
                <data android:mimeType="video/*" />
                <data android:mimeType="application/*" />
            </intent-filter>
        </activity>"""),
        ], src)

    edit("flutter/android/app/src/main/kotlin/com/carriez/flutter_hbb/MainActivity.kt", [
        ("""        val rdClipboardManager: RdClipboardManager?
            get() = _rdClipboardManager;
    }""",
         """        val rdClipboardManager: RdClipboardManager?
            get() = _rdClipboardManager;
        @Volatile
        var pendingSharePayload: Map<String, Any>? = null
    }"""),
        ("""        if (_rdClipboardManager == null) {
            _rdClipboardManager = RdClipboardManager(getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager)
            FFI.setClipboardManager(_rdClipboardManager!!)
        }
    }""",
         """        if (_rdClipboardManager == null) {
            _rdClipboardManager = RdClipboardManager(getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager)
            FFI.setClipboardManager(_rdClipboardManager!!)
        }
        handleIncomingShareIntent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIncomingShareIntent(intent)
    }

    private fun handleIncomingShareIntent(intent: Intent?) {
        if (intent == null) return
        val action = intent.action ?: return
        if (action != Intent.ACTION_SEND && action != Intent.ACTION_SEND_MULTIPLE) return

        val files = ArrayList<String>()
        val text = intent.getStringExtra(Intent.EXTRA_TEXT) ?: ""
        val shareRoot = File(cacheDir, "cy_shared")
        if (shareRoot.exists()) {
            val cutoff = System.currentTimeMillis() - 2L * 3600L * 1000L
            shareRoot.listFiles()?.forEach { child ->
                if (child.lastModified() < cutoff) {
                    child.deleteRecursively()
                }
            }
        }
        val batchDir = File(shareRoot, System.currentTimeMillis().toString())
        batchDir.mkdirs()

        val uris = ArrayList<Uri>()
        if (action == Intent.ACTION_SEND) {
            val single: Uri? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
            } else {
                @Suppress("DEPRECATION")
                intent.getParcelableExtra(Intent.EXTRA_STREAM)
            }
            if (single != null) uris.add(single)
        } else {
            val multi: ArrayList<Uri>? = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
            } else {
                @Suppress("DEPRECATION")
                intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM)
            }
            if (multi != null) uris.addAll(multi)
        }

        var totalBytes = 0L
        val maxBytes = 200L * 1024L * 1024L
        for (uri in uris.take(20)) {
            try {
                var displayName = "shared_${System.currentTimeMillis()}"
                contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                    if (c.moveToFirst()) {
                        val idx = c.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                        if (idx >= 0) {
                            val n = c.getString(idx)
                            if (!n.isNullOrBlank()) displayName = n
                        }
                    }
                }
                val safeName = buildString {
                    for (ch in displayName) {
                        if (ch.isWhitespace() || ch in charArrayOf('\\\\', '/', ':', '*', '?', '"', '<', '>', '|')) append('_') else append(ch)
                    }
                }.trim('_').ifEmpty { "shared_file" }
                var outFile = File(batchDir, safeName)
                var suffix = 1
                while (outFile.exists() && suffix < 100) {
                    val dot = safeName.lastIndexOf('.')
                    val nextName = if (dot > 0) "${safeName.substring(0, dot)}_${suffix}${safeName.substring(dot)}" else "${safeName}_${suffix}"
                    outFile = File(batchDir, nextName)
                    suffix++
                }
                contentResolver.openInputStream(uri)?.use { input ->
                    FileOutputStream(outFile).use { output ->
                        val buf = ByteArray(8192)
                        while (true) {
                            val read = input.read(buf)
                            if (read <= 0) break
                            totalBytes += read
                            if (totalBytes > maxBytes) {
                                break
                            }
                            output.write(buf, 0, read)
                        }
                    }
                }
                if (totalBytes <= maxBytes && outFile.exists() && outFile.length() > 0) {
                    files.add(outFile.absolutePath)
                } else if (outFile.exists()) {
                    outFile.delete()
                }
            } catch (e: Exception) {
                Log.w(logTag, "share copy failed: ${e.message}")
            }
        }

        if (files.isNotEmpty() || text.isNotBlank()) {
            pendingSharePayload = mapOf(
                "files" to files,
                "text" to text
            )
            flutterMethodChannel?.invokeMethod("on_cy_shared_payload", pendingSharePayload)
        }
    }"""),
        ("""                "try_sync_clipboard" -> {
                    rdClipboardManager?.syncClipboard(true)
                    result.success(true)
                }""",
         """                "try_sync_clipboard" -> {
                    rdClipboardManager?.syncClipboard(true)
                    result.success(true)
                }
                "cy_take_shared_payload" -> {
                    val payload = pendingSharePayload
                    pendingSharePayload = null
                    result.success(payload)
                }"""),
    ], src)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="RustDesk 官方源码根目录")
    ap.add_argument("--icon", required=True, help="主图标 PNG")
    ap.add_argument("--icon-small", help="小尺寸简化图标 PNG")
    ap.add_argument("--host", default=os.environ.get("CHUANYUE_SERVER_HOST", DEFAULT_HOST),
                    help="ID 服务器域名或 IP（必填，读 CHUANYUE_SERVER_HOST）")
    ap.add_argument("--legacy-hosts", default=os.environ.get("CHUANYUE_LEGACY_HOSTS", ""),
                    help="可选：逗号分隔的历史域名或旧 IP（用于绕过代理与自动迁移）")
    ap.add_argument("--relay", default=os.environ.get("CHUANYUE_RELAY_SERVER", ""),
                    help="中继服务器（默认留空，自动跟随 hbbs -r 下发）")
    ap.add_argument("--api-server", default=os.environ.get("CHUANYUE_API_SERVER", ""),
                    help="API 服务器 URL，默认 https://<host>；传 NONE 关闭")
    ap.add_argument("--key", default=os.environ.get("CHUANYUE_PUB_KEY", ""),
                    help="服务端公钥 Ed25519 pubkey，建议通过环境变量 CHUANYUE_PUB_KEY 传入")
    ap.add_argument("--preview-dir", help="导出预览图标目录")
    ap.add_argument("--skip-icons", action="store_true", help="仅测试文本补丁，跳过图标生成")
    ap.add_argument(
        "--build-num",
        type=int,
        default=int(os.environ.get("CHUANYUE_BUILD_NUM", str(CHUANYUE_BUILD))),
        help=f"川岳递增内部版本号（默认 {CHUANYUE_BUILD}，生成 pubspec version {UPSTREAM_BASE_VERSION}-vN+{UPSTREAM_PUBSPEC_BUILD}+N）",
    )
    ap.add_argument(
        "--android-controller-only",
        action="store_true",
        default=os.environ.get("CHUANYUE_ANDROID_CONTROLLER_ONLY", "").strip().lower() in ("1", "true", "yes", "y"),
        help="Android 纯控制端精简版：移除无障碍/录屏/悬浮窗/开机自启权限与服务，防止手机反诈拦截",
    )
    a = ap.parse_args()

    host = a.host.strip()
    legacy_hosts = [x.strip() for x in a.legacy_hosts.split(",") if x.strip()]
    relay = a.relay.strip()
    api_server = a.api_server.strip() or f"https://{host}"
    pub_key = a.key.strip()

    if not host:
        sys.exit("[失败] 必须指定 --host 或设置环境变量 CHUANYUE_SERVER_HOST")
    if not pub_key or pub_key.startswith("<"):
        sys.exit("[失败] 必须通过 --key 或环境变量 CHUANYUE_PUB_KEY 传入真实服务端公钥（不要写死占位符）")

    src = Path(a.src).resolve()
    if not (src / "libs/hbb_common/src/config.rs").exists():
        sys.exit("[失败] 源码目录里没有 libs/hbb_common（克隆时要带 --recurse-submodules）")

    text_changes(src, host, relay, api_server, pub_key, android_controller_only=a.android_controller_only)
    apply_v4_optimizations(src)
    apply_v5_optimizations(src, host, api_server, build_num=a.build_num, legacy_hosts=legacy_hosts)
    apply_v8_ui_overhaul(src, android_controller_only=a.android_controller_only)
    apply_v10_performance_clean(src)
    apply_v11_piulink_engine(src)
    apply_v13_direct_and_encoder(src, host)
    apply_v14_domain_migration(src, host, legacy_hosts=legacy_hosts)
    apply_v16_reconnect_and_punch(src)
    apply_v17_fix_reconnect_deadlock(src)
    apply_v19_p2p_and_smooth_encode(src)
    if a.android_controller_only:
        apply_android_controller_only(src)
    apply_v24_office_and_alias_fixes(src, android_controller_only=a.android_controller_only)

    bg = (0, 80, 143)
    if not a.skip_icons:
        big = load_icon(a.icon)
        small = load_icon(a.icon_small) if a.icon_small else big
        bg = apply_icons(src, big, small)
        if a.preview_dir:
            Path(a.preview_dir).mkdir(parents=True, exist_ok=True)
            rs(big, 256).save(f"{a.preview_dir}/preview-256.png")
            rs(small, 32).save(f"{a.preview_dir}/preview-32.png")

    api_desc = "已关闭" if api_server.upper() == "NONE" else api_server
    mode_desc = "Android纯控制端(已移除无障碍/录屏/悬浮窗/开机自启)" if a.android_controller_only else "完整版"
    print(
        f"完成：改动 {len(set(changed))} 个文件 | 模式={mode_desc} | "
        f"ID={host} | Relay={relay or '(dynamic via hbbs -r)'} | API={api_desc} | "
        f"默认预设: quality={DEFAULT_IMAGE_QUALITY}, codec={DEFAULT_CODEC_PREF}, fps={DEFAULT_CUSTOM_FPS}, udp-punch=Y, direct=N | "
        f"自适应图标背景色 #{bg[0]:02X}{bg[1]:02X}{bg[2]:02X}"
    )


if __name__ == "__main__":
    main()
