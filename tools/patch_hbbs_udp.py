#!/usr/bin/env python3
"""川岳远程 v13：为自建开源 hbbs（a04cdde0 + PR #706）安全补齐 UDP/KCP 打洞、IPv6 透传与完整 WebRTC ICE 信令。

改动范围：
1. libs/hbb_common/protos/rendezvous.proto：
   对齐 RustDesk 1.5.3（hbb_common@fae47e02）的 WebRTC SDP 与 IceCandidate 字段。
2. src/rendezvous_server.rs：
   - handle_udp 支持 UDP TestNatRequest（极简 ~6 字节 TestNatResponse，无 UDP 放大风险）。
   - handle_punch_hole_request 透传 udp_port / force_relay / upnp_port / socket_addr_v6 / webrtc_sdp_offer。
   - handle_udp 安全处理 PunchHoleSent（零 UDP 回包、校验在线 peer IP 与等待中的 tcp_punch，
     经 PR #706 加密 TCP sink 返回 is_udp=true 与 webrtc_sdp_answer；当携带 answer 时保留 sink 供 Trickle ICE 复用）。
   - handle_hole_sent / handle_local_addr / RelayResponse 透传 socket_addr_v6、upnp_port 与 webrtc_sdp_answer，
     并在携带 webrtc_sdp_answer 时保留 tcp_punch sink。
   - 新增 handle_tcp / handle_udp 对 IceCandidate 的双向安全转发（保持控制端与被控端信令 TCP 长连）。
   - 保留原有单测 udp_punch_hole_test_nat_and_relay_to_tcp，并新增 webrtc_sdp_and_ice_candidate_relay 单测。
"""
import argparse
import sys
from pathlib import Path


def _stdio_utf8():
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_stdio_utf8()

TEST_ANCHOR = """        if max > 0 {
            // the oldest half is evicted and the newest kept
            assert_eq!(lock.front().unwrap().to_id, format!("peer{}", max % 31));
            assert_eq!(lock.back().unwrap().to_id, format!("peer{}", (max * 2 - 1) % 31));
        }
    }
}"""

TEST_REPLACEMENT = """        if max > 0 {
            // the oldest half is evicted and the newest kept
            assert_eq!(lock.front().unwrap().to_id, format!("peer{}", max % 31));
            assert_eq!(lock.back().unwrap().to_id, format!("peer{}", (max * 2 - 1) % 31));
        }
    }

    #[hbb_common::tokio::test]
    async fn udp_punch_hole_test_nat_and_relay_to_tcp() {
        let db_path = std::env::temp_dir().join(format!(
            "hbbs_udp_punch_test_{}.sqlite3",
            std::process::id()
        ));

        let (_server_pk, server_sk) = sign::gen_keypair();
        let pm = PeerMap::new_with_db_url(db_path.to_str().unwrap())
            .await
            .expect("PeerMap::new_with_db_url must succeed");
        let (tx, _rx) = mpsc::unbounded_channel::<Data>();
        let mut server = RendezvousServer {
            tcp_punch: Arc::new(Mutex::new(HashMap::new())),
            pm,
            tx,
            relay_servers: Default::default(),
            relay_servers0: Default::default(),
            rendezvous_servers: Arc::new(Vec::new()),
            inner: Arc::new(Inner {
                serial: 0,
                version: String::new(),
                software_url: String::new(),
                mask: None,
                local_ip: String::new(),
                sk: Some(server_sk),
            }),
        };

        // Step 1. UDP TestNatRequest must return a minimal TestNatResponse with caller port.
        let mut srv_sock = FramedSocket::new("127.0.0.1:0").await.unwrap();
        let mut probe_sock = FramedSocket::new("127.0.0.1:0").await.unwrap();
        let probe_addr = probe_sock.local_addr().unwrap();
        let srv_addr = srv_sock.local_addr().unwrap();
        let mut tn_req = RendezvousMessage::new();
        tn_req.set_test_nat_request(TestNatRequest::default());
        probe_sock.send(&tn_req, srv_addr).await.unwrap();
        if let Some(Ok((bytes, peer))) = srv_sock.next_timeout(1000).await {
            server.handle_udp(&bytes, peer.into(), &mut srv_sock, "").await.unwrap();
        } else {
            panic!("expected TestNatRequest packet");
        }
        if let Some(Ok((resp_bytes, _))) = probe_sock.next_timeout(1000).await {
            let resp = RendezvousMessage::parse_from_bytes(&resp_bytes).unwrap();
            match resp.union {
                Some(rendezvous_message::Union::TestNatResponse(r)) => {
                    assert_eq!(r.port as u16, probe_addr.port());
                }
                other => panic!("expected TestNatResponse, got {:?}", other),
            }
        } else {
            panic!("expected TestNatResponse packet");
        }

        // Step 2. Register an online peer via update_pk and verify cross-network PunchHole forwards udp_port.
        let peer_id = "cyudp001".to_owned();
        let host_sig_addr: SocketAddr = "198.51.100.10:21119".parse().unwrap();
        let peer_lock = server.pm.get_or(&peer_id).await;
        let reg_res = server
            .pm
            .update_pk(
                peer_id.clone(),
                peer_lock,
                host_sig_addr,
                Bytes::from_static(b"test-uuid-001"),
                Bytes::from_static(&[1u8; 32]),
                host_sig_addr.ip().to_string(),
            )
            .await;
        assert_eq!(reg_res, register_pk_response::Result::OK);

        let ctrl_addr: SocketAddr = "203.0.113.20:41001".parse().unwrap();
        let (msg_out, to_addr) = server
            .handle_punch_hole_request(
                ctrl_addr,
                PunchHoleRequest {
                    id: peer_id.clone(),
                    udp_port: 43210,
                    nat_type: NatType::ASYMMETRIC.into(),
                    ..Default::default()
                },
                "",
                false,
            )
            .await
            .unwrap();
        assert_eq!(to_addr, Some(host_sig_addr));
        match msg_out.union {
            Some(rendezvous_message::Union::PunchHole(ph)) => {
                assert_eq!(ph.udp_port, 43210);
            }
            other => panic!("expected PunchHole, got {:?}", other),
        }

        // Step 3. Stash an encrypted TCP sink for controller, reject spoofed IP UDP PunchHoleSent,
        //    then accept matching IP UDP PunchHoleSent and deliver is_udp=true PunchHoleResponse.
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let laddr = listener.local_addr().unwrap();
        let accept_fut = listener.accept();
        let (tcp_srv_res, tcp_cli_res) = tokio::join!(accept_fut, TcpStream::connect(laddr));
        let (tcp_srv, _) = tcp_srv_res.unwrap();
        let mut tcp_cli = tcp_cli_res.unwrap();

        let framed = Framed::new(tcp_srv, BytesCodec::new());
        let (sink, _stream) = framed.split();
        let plain_key = sodiumoxide::crypto::secretbox::gen_key();
        let enc_srv: EncryptState = Arc::new(Mutex::new(Some(Encrypt::new(plain_key.clone()))));
        let mut enc_cli = Encrypt::new(plain_key);
        server
            .tcp_punch
            .lock()
            .await
            .insert(try_into_v4(ctrl_addr), (Sink::TcpStream(sink), enc_srv));

        let mut phs = RendezvousMessage::new();
        phs.set_punch_hole_sent(PunchHoleSent {
            socket_addr: AddrMangle::encode(ctrl_addr).into(),
            id: peer_id,
            nat_type: NatType::ASYMMETRIC.into(),
            ..Default::default()
        });
        let phs_bytes = BytesMut::from(&phs.write_to_bytes().unwrap()[..]);

        // Spoofed IP must be ignored and keep tcp_punch intact.
        let spoof_addr: SocketAddr = "198.51.100.99:50000".parse().unwrap();
        server.handle_udp(&phs_bytes, spoof_addr, &mut srv_sock, "").await.unwrap();
        assert!(server.tcp_punch.lock().await.contains_key(&try_into_v4(ctrl_addr)));

        // Valid IP from peer's new UDP socket must forward PunchHoleResponse { is_udp: true }.
        let host_udp_addr: SocketAddr = "198.51.100.10:54321".parse().unwrap();
        server.handle_udp(&phs_bytes, host_udp_addr, &mut srv_sock, "").await.unwrap();

        let frame = read_frame(&mut tcp_cli).await;
        let mut dec_bytes = BytesMut::from(&frame[..]);
        enc_cli.dec(&mut dec_bytes).unwrap();
        let delivered = RendezvousMessage::parse_from_bytes(&dec_bytes).unwrap();
        match delivered.union {
            Some(rendezvous_message::Union::PunchHoleResponse(r)) => {
                assert!(r.is_udp, "UDP PunchHoleSent must set is_udp = true");
                assert_eq!(AddrMangle::decode(&r.socket_addr), host_udp_addr);
            }
            other => panic!("expected PunchHoleResponse, got {:?}", other),
        }
        assert!(server.tcp_punch.lock().await.is_empty());

        let _ = std::fs::remove_file(&db_path);
        let _ = std::fs::remove_file(format!("{}-shm", db_path.display()));
        let _ = std::fs::remove_file(format!("{}-wal", db_path.display()));
    }

    #[hbb_common::tokio::test]
    async fn webrtc_sdp_and_ice_candidate_relay() {
        let db_path = std::env::temp_dir().join(format!(
            "hbbs_webrtc_ice_test_{}.sqlite3",
            std::process::id()
        ));

        let (_server_pk, server_sk) = sign::gen_keypair();
        let pm = PeerMap::new_with_db_url(db_path.to_str().unwrap())
            .await
            .expect("PeerMap::new_with_db_url must succeed");
        let (tx, mut rx) = mpsc::unbounded_channel::<Data>();
        let mut server = RendezvousServer {
            tcp_punch: Arc::new(Mutex::new(HashMap::new())),
            pm,
            tx,
            relay_servers: Default::default(),
            relay_servers0: Default::default(),
            rendezvous_servers: Arc::new(Vec::new()),
            inner: Arc::new(Inner {
                serial: 0,
                version: String::new(),
                software_url: String::new(),
                mask: None,
                local_ip: String::new(),
                sk: Some(server_sk),
            }),
        };

        let peer_id = "cyice001".to_owned();
        let host_sig_addr: SocketAddr = "198.51.100.20:21119".parse().unwrap();
        let peer_lock = server.pm.get_or(&peer_id).await;
        assert_eq!(
            server
                .pm
                .update_pk(
                    peer_id.clone(),
                    peer_lock,
                    host_sig_addr,
                    Bytes::from_static(b"test-uuid-ice"),
                    Bytes::from_static(&[2u8; 32]),
                    host_sig_addr.ip().to_string(),
                )
                .await,
            register_pk_response::Result::OK
        );

        let ctrl_addr: SocketAddr = "203.0.113.30:42001".parse().unwrap();
        let (msg_out, to_addr) = server
            .handle_punch_hole_request(
                ctrl_addr,
                PunchHoleRequest {
                    id: peer_id.clone(),
                    udp_port: 43211,
                    nat_type: NatType::SYMMETRIC.into(),
                    webrtc_sdp_offer: "webrtc://offer-payload".to_owned(),
                    ..Default::default()
                },
                "",
                false,
            )
            .await
            .unwrap();
        assert_eq!(to_addr, Some(host_sig_addr));
        match msg_out.union {
            Some(rendezvous_message::Union::PunchHole(ph)) => {
                assert_eq!(ph.webrtc_sdp_offer, "webrtc://offer-payload");
                assert_eq!(ph.udp_port, 43211);
            }
            other => panic!("expected PunchHole, got {:?}", other),
        }

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let laddr = listener.local_addr().unwrap();
        let (tcp_srv_res, tcp_cli_res) = tokio::join!(listener.accept(), TcpStream::connect(laddr));
        let (tcp_srv, _) = tcp_srv_res.unwrap();
        let mut tcp_cli = tcp_cli_res.unwrap();
        let (sink, _stream) = Framed::new(tcp_srv, BytesCodec::new()).split();
        let plain_key = sodiumoxide::crypto::secretbox::gen_key();
        let enc_srv: EncryptState = Arc::new(Mutex::new(Some(Encrypt::new(plain_key.clone()))));
        let mut enc_cli = Encrypt::new(plain_key);
        server
            .tcp_punch
            .lock()
            .await
            .insert(try_into_v4(ctrl_addr), (Sink::TcpStream(sink), enc_srv.clone()));

        // Host returns webrtc_sdp_answer over UDP PunchHoleSent -> must keep tcp_punch entry alive!
        let mut srv_sock = FramedSocket::new("127.0.0.1:0").await.unwrap();
        let mut phs = RendezvousMessage::new();
        phs.set_punch_hole_sent(PunchHoleSent {
            socket_addr: AddrMangle::encode(ctrl_addr).into(),
            id: peer_id.clone(),
            nat_type: NatType::ASYMMETRIC.into(),
            webrtc_sdp_answer: "webrtc://answer-payload".to_owned(),
            ..Default::default()
        });
        let phs_bytes = BytesMut::from(&phs.write_to_bytes().unwrap()[..]);
        let host_udp_addr: SocketAddr = "198.51.100.20:54322".parse().unwrap();
        server.handle_udp(&phs_bytes, host_udp_addr, &mut srv_sock, "").await.unwrap();

        let frame1 = read_frame(&mut tcp_cli).await;
        let mut dec1 = BytesMut::from(&frame1[..]);
        enc_cli.dec(&mut dec1).unwrap();
        let resp1 = RendezvousMessage::parse_from_bytes(&dec1).unwrap();
        match resp1.union {
            Some(rendezvous_message::Union::PunchHoleResponse(r)) => {
                assert_eq!(r.webrtc_sdp_answer, "webrtc://answer-payload");
                assert!(r.is_udp);
            }
            other => panic!("expected PunchHoleResponse, got {:?}", other),
        }
        assert!(
            server.tcp_punch.lock().await.contains_key(&try_into_v4(ctrl_addr)),
            "tcp_punch must stay alive after webrtc_sdp_answer for Trickle ICE"
        );

        // Controller -> Host IceCandidate over handle_tcp must keep connection alive and forward to host_sig_addr.
        let mut ice_up = RendezvousMessage::new();
        ice_up.set_ice_candidate(IceCandidate {
            id: peer_id.clone(),
            session_key: "sess-123".to_owned(),
            candidate: "candidate:1 1 UDP 2130706431 203.0.113.30 50000 typ host".to_owned(),
            ..Default::default()
        });
        let ice_up_bytes = ice_up.write_to_bytes().unwrap();
        let mut none_sink: Option<Sink> = None;
        let mut none_sk = None;
        let keep_conn = server
            .handle_tcp(&ice_up_bytes, &mut none_sink, ctrl_addr, "", false, &enc_srv, &mut none_sk)
            .await;
        assert!(keep_conn, "handle_tcp must return true for IceCandidate");
        match rx.try_recv().unwrap() {
            Data::Msg(msg, dst) => {
                assert_eq!(dst, host_sig_addr);
                match msg.union {
                    Some(rendezvous_message::Union::IceCandidate(ic)) => {
                        assert_eq!(ic.session_key, "sess-123");
                        assert_eq!(AddrMangle::decode(&ic.socket_addr), ctrl_addr);
                    }
                    other => panic!("expected IceCandidate to peer, got {:?}", other),
                }
            }
            _ => panic!("expected Data::Msg"),
        }

        // Host -> Controller IceCandidate over handle_tcp must reach controller's kept encrypted sink.
        let mut ice_down = RendezvousMessage::new();
        ice_down.set_ice_candidate(IceCandidate {
            socket_addr: AddrMangle::encode(ctrl_addr).into(),
            session_key: "sess-123".to_owned(),
            candidate: "candidate:2 1 UDP 1694498815 198.51.100.20 51000 typ srflx".to_owned(),
            ..Default::default()
        });
        let ice_down_bytes = ice_down.write_to_bytes().unwrap();
        let keep_peer_conn = server
            .handle_tcp(&ice_down_bytes, &mut none_sink, host_sig_addr, "", false, &enc_srv, &mut none_sk)
            .await;
        assert!(keep_peer_conn, "handle_tcp must return true for host IceCandidate");

        let frame2 = read_frame(&mut tcp_cli).await;
        let mut dec2 = BytesMut::from(&frame2[..]);
        enc_cli.dec(&mut dec2).unwrap();
        let resp2 = RendezvousMessage::parse_from_bytes(&dec2).unwrap();
        match resp2.union {
            Some(rendezvous_message::Union::IceCandidate(ic)) => {
                assert_eq!(ic.session_key, "sess-123");
                assert!(ic.candidate.contains("198.51.100.20 51000"));
            }
            other => panic!("expected IceCandidate to controller, got {:?}", other),
        }

        let _ = std::fs::remove_file(&db_path);
        let _ = std::fs::remove_file(format!("{}-shm", db_path.display()));
        let _ = std::fs::remove_file(format!("{}-wal", db_path.display()));
    }
}"""


def edit(path: Path, pairs):
    t = path.read_text(encoding="utf-8")
    o = t
    for old, new in pairs:
        if new in t:
            continue
        elif old in t:
            t = t.replace(old, new)
        else:
            sys.exit(f"[失败] {path}: 找不到 {old!r}")
    if t != o:
        path.write_text(t, encoding="utf-8")
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="rustdesk-server 源码根目录")
    a = ap.parse_args()
    src = Path(a.src).resolve()
    target = src / "src/rendezvous_server.rs"
    proto = src / "libs/hbb_common/protos/rendezvous.proto"
    if not target.exists():
        sys.exit(f"[失败] 找不到 {target}")
    if not proto.exists():
        sys.exit(f"[失败] 找不到 {proto}")

    proto_pairs = [
        (
            """  bytes socket_addr_v6 = 10;
  string switch_code = 11;
}""",
            """  bytes socket_addr_v6 = 10;
  string switch_code = 11;
  string webrtc_sdp_offer = 12;
}""",
        ),
        (
            """  ControlPermissions control_permissions = 8;
  ControlledContext controlled_context = 9;
}""",
            """  ControlPermissions control_permissions = 8;
  ControlledContext controlled_context = 9;
  string webrtc_sdp_offer = 10;
}""",
        ),
        (
            """  int32 upnp_port = 6;
  bytes socket_addr_v6 = 7;
}""",
            """  int32 upnp_port = 6;
  bytes socket_addr_v6 = 7;
  string webrtc_sdp_answer = 8;
}""",
        ),
        (
            """  int32 upnp_port = 10;
  bytes socket_addr_v6 = 11;
}""",
            """  int32 upnp_port = 10;
  bytes socket_addr_v6 = 11;
  string webrtc_sdp_answer = 12;
}""",
        ),
        (
            """  bytes socket_addr_v6 = 10;
  int32 upnp_port = 11;
}""",
            """  bytes socket_addr_v6 = 10;
  int32 upnp_port = 11;
  string webrtc_sdp_answer = 12;
}""",
        ),
        (
            """    HttpProxyRequest http_proxy_request = 27;
    HttpProxyResponse http_proxy_response = 28;
  }
}""",
            """    HttpProxyRequest http_proxy_request = 27;
    HttpProxyResponse http_proxy_response = 28;
    IceCandidate ice_candidate = 29;
  }
}

message IceCandidate {
  string id = 1;
  bytes socket_addr = 2;
  string session_key = 3;
  string candidate = 4;
}""",
        ),
    ]

    rs_pairs = [
        # 1) handle_udp: TestNatRequest, secure zero-amplification PunchHoleSent, and IceCandidate
        (
            """                Some(rendezvous_message::Union::PunchHoleSent(phs)) => {
                    // UDP PunchHoleSent is intentionally unsupported to avoid UDP reflection/amplification
                }""",
            """                Some(rendezvous_message::Union::TestNatRequest(_)) => {
                    // chuanyue v11: reply with minimal TestNatResponse (~6B) so NAT detection works without amplification
                    let mut msg_out = RendezvousMessage::new();
                    msg_out.set_test_nat_response(TestNatResponse {
                        port: addr.port() as _,
                        ..Default::default()
                    });
                    socket.send(&msg_out, addr).await?;
                }
                Some(rendezvous_message::Union::PunchHoleSent(phs)) => {
                    // chuanyue v13: verify online peer IP and stashed controller tcp_punch, then relay over encrypted TCP (0 UDP reflection)
                    let addr_a = AddrMangle::decode(&phs.socket_addr);
                    let valid_peer = if let Some(peer) = self.pm.get_in_memory(&phs.id).await {
                        let peer_addr = peer.read().await.socket_addr;
                        peer_addr.port() != 0 && try_into_v4(addr).ip() == try_into_v4(peer_addr).ip()
                    } else {
                        false
                    };
                    if valid_peer && self.tcp_punch.lock().await.contains_key(&try_into_v4(addr_a)) {
                        let has_webrtc = !phs.webrtc_sdp_answer.is_empty();
                        let mut msg_out = RendezvousMessage::new();
                        let mut p = PunchHoleResponse {
                            socket_addr: AddrMangle::encode(addr).into(),
                            pk: self.get_pk(&phs.version, phs.id).await,
                            relay_server: phs.relay_server.clone(),
                            is_udp: true,
                            upnp_port: phs.upnp_port,
                            socket_addr_v6: phs.socket_addr_v6.clone(),
                            webrtc_sdp_answer: phs.webrtc_sdp_answer,
                            ..Default::default()
                        };
                        if let Ok(t) = phs.nat_type.enum_value() {
                            p.set_nat_type(t);
                        }
                        msg_out.set_punch_hole_response(p);
                        if has_webrtc {
                            self.send_to_tcp_keep(msg_out, addr_a).await;
                        } else {
                            self.send_to_tcp(msg_out, addr_a).await;
                        }
                    }
                }
                Some(rendezvous_message::Union::IceCandidate(mut ice)) => {
                    if !ice.session_key.is_empty()
                        && ice.session_key.len() <= 128
                        && ice.candidate.len() <= 2048
                        && !ice.socket_addr.is_empty()
                    {
                        let addr_a = AddrMangle::decode(&ice.socket_addr);
                        if self.tcp_punch.lock().await.contains_key(&try_into_v4(addr_a)) {
                            ice.socket_addr = Default::default();
                            let mut msg_out = RendezvousMessage::new();
                            msg_out.set_ice_candidate(ice);
                            self.send_to_tcp_keep(msg_out, addr_a).await;
                        }
                    }
                }""",
        ),
        # 2) handle_tcp: keep tcp_punch alive on RelayResponse with webrtc_sdp_answer & relay bidirectional IceCandidate
        (
            """                    msg_out.set_relay_response(rr);
                    allow_err!(self.send_to_tcp_sync(msg_out, addr_b).await);
                }""",
            """                    let has_webrtc = !rr.webrtc_sdp_answer.is_empty();
                    msg_out.set_relay_response(rr);
                    if has_webrtc {
                        self.send_to_tcp_keep(msg_out, addr_b).await;
                        return true;
                    } else {
                        allow_err!(self.send_to_tcp_sync(msg_out, addr_b).await);
                    }
                }""",
        ),
        (
            """                Some(rendezvous_message::Union::LocalAddr(la)) => {
                    allow_err!(self.handle_local_addr(la, addr, None).await);
                }""",
            """                Some(rendezvous_message::Union::LocalAddr(la)) => {
                    allow_err!(self.handle_local_addr(la, addr, None).await);
                }
                Some(rendezvous_message::Union::IceCandidate(mut ice)) => {
                    if ice.session_key.is_empty()
                        || ice.session_key.len() > 128
                        || ice.candidate.len() > 2048
                    {
                        return false;
                    }
                    if !ice.id.is_empty() {
                        if let Some(peer) = self.pm.get_in_memory(&ice.id).await {
                            let peer_addr = peer.read().await.socket_addr;
                            if peer_addr.port() != 0 {
                                ice.socket_addr = AddrMangle::encode(addr).into();
                                let mut msg_out = RendezvousMessage::new();
                                msg_out.set_ice_candidate(ice);
                                self.tx.send(Data::Msg(msg_out.into(), peer_addr)).ok();
                            }
                        }
                        return true;
                    } else if !ice.socket_addr.is_empty() {
                        let addr_a = AddrMangle::decode(&ice.socket_addr);
                        ice.socket_addr = Default::default();
                        let mut msg_out = RendezvousMessage::new();
                        msg_out.set_ice_candidate(ice);
                        self.send_to_tcp_keep(msg_out, addr_a).await;
                        return true;
                    }
                    return false;
                }""",
        ),
        # 3) TCP handle_hole_sent: preserve upnp_port, socket_addr_v6, webrtc_sdp_answer and keep tcp_punch when WebRTC active
        (
            """        let mut p = PunchHoleResponse {
            socket_addr: AddrMangle::encode(addr).into(),
            pk: self.get_pk(&phs.version, phs.id).await,
            relay_server: phs.relay_server.clone(),
            ..Default::default()
        };
        if let Ok(t) = phs.nat_type.enum_value() {
            p.set_nat_type(t);
        }
        msg_out.set_punch_hole_response(p);
        if let Some(socket) = socket {
            socket.send(&msg_out, addr_a).await?;
        } else {
            self.send_to_tcp(msg_out, addr_a).await;
        }""",
            """        let has_webrtc = !phs.webrtc_sdp_answer.is_empty();
        let mut p = PunchHoleResponse {
            socket_addr: AddrMangle::encode(addr).into(),
            pk: self.get_pk(&phs.version, phs.id).await,
            relay_server: phs.relay_server.clone(),
            upnp_port: phs.upnp_port,
            socket_addr_v6: phs.socket_addr_v6.clone(),
            webrtc_sdp_answer: phs.webrtc_sdp_answer,
            ..Default::default()
        };
        if let Ok(t) = phs.nat_type.enum_value() {
            p.set_nat_type(t);
        }
        msg_out.set_punch_hole_response(p);
        if let Some(socket) = socket {
            socket.send(&msg_out, addr_a).await?;
        } else if has_webrtc {
            self.send_to_tcp_keep(msg_out, addr_a).await;
        } else {
            self.send_to_tcp(msg_out, addr_a).await;
        }""",
        ),
        # 4) TCP handle_local_addr: preserve socket_addr_v6
        (
            """        let mut p = PunchHoleResponse {
            socket_addr: la.local_addr.clone(),
            pk: self.get_pk(&la.version, la.id).await,
            relay_server: la.relay_server,
            ..Default::default()
        };""",
            """        let mut p = PunchHoleResponse {
            socket_addr: la.local_addr.clone(),
            pk: self.get_pk(&la.version, la.id).await,
            relay_server: la.relay_server,
            socket_addr_v6: la.socket_addr_v6.clone(),
            ..Default::default()
        };""",
        ),
        # 5) handle_punch_hole_request: forward udp_port, force_relay, upnp_port, socket_addr_v6, webrtc_sdp_offer
        (
            """                msg_out.set_fetch_local_addr(FetchLocalAddr {
                    socket_addr,
                    relay_server,
                    ..Default::default()
                });""",
            """                msg_out.set_fetch_local_addr(FetchLocalAddr {
                    socket_addr,
                    relay_server,
                    socket_addr_v6: ph.socket_addr_v6,
                    ..Default::default()
                });""",
        ),
        (
            """                msg_out.set_punch_hole(PunchHole {
                    socket_addr,
                    nat_type: ph.nat_type,
                    relay_server,
                    ..Default::default()
                });""",
            """                msg_out.set_punch_hole(PunchHole {
                    socket_addr,
                    nat_type: ph.nat_type,
                    relay_server,
                    udp_port: ph.udp_port,
                    force_relay: ph.force_relay,
                    upnp_port: ph.upnp_port,
                    socket_addr_v6: ph.socket_addr_v6,
                    webrtc_sdp_offer: ph.webrtc_sdp_offer,
                    ..Default::default()
                });""",
        ),
        # 6) Add send_to_tcp_keep right after send_to_tcp so Trickle ICE candidates reuse encrypted sink
        (
            """    #[inline]
    async fn send_to_tcp(&mut self, msg: RendezvousMessage, addr: SocketAddr) {
        let stashed = self.tcp_punch.lock().await.remove(&try_into_v4(addr));
        let (mut sink, encrypt) = Self::unstash(stashed);
        tokio::spawn(async move {
            Self::send_to_sink(&mut sink, msg, &encrypt).await;
        });
    }""",
            """    #[inline]
    async fn send_to_tcp(&mut self, msg: RendezvousMessage, addr: SocketAddr) {
        let stashed = self.tcp_punch.lock().await.remove(&try_into_v4(addr));
        let (mut sink, encrypt) = Self::unstash(stashed);
        tokio::spawn(async move {
            Self::send_to_sink(&mut sink, msg, &encrypt).await;
        });
    }

    async fn send_to_tcp_keep(&mut self, msg: RendezvousMessage, addr: SocketAddr) {
        let key = try_into_v4(addr);
        let mut arm_weak = None;
        {
            let mut guard = self.tcp_punch.lock().await;
            let ok = if let Some((sink, encrypt)) = guard.get_mut(&key) {
                let sent = if let Ok(mut bytes) = msg.write_to_bytes() {
                    if let Some(enc) = encrypt.lock().await.as_mut() {
                        bytes = enc.enc(&bytes);
                    }
                    match sink {
                        Sink::TcpStream(s) => {
                            matches!(timeout(1000, s.send(Bytes::from(bytes))).await, Ok(Ok(())))
                        }
                        Sink::Ws(ws) => matches!(
                            timeout(1000, ws.send(tungstenite::Message::Binary(Bytes::from(bytes)))).await,
                            Ok(Ok(()))
                        ),
                    }
                } else {
                    false
                };
                if sent && Arc::weak_count(encrypt) == 0 {
                    arm_weak = Some(Arc::downgrade(encrypt));
                }
                sent
            } else {
                return;
            };
            if !ok {
                guard.remove(&key);
                return;
            }
        }
        if let Some(weak_enc) = arm_weak {
            let tcp_punch_map = self.tcp_punch.clone();
            tokio::spawn(async move {
                tokio::time::sleep(std::time::Duration::from_secs(15)).await;
                let mut guard = tcp_punch_map.lock().await;
                let should_evict = guard
                    .get(&key)
                    .and_then(|(_, cur_enc)| weak_enc.upgrade().map(|orig| Arc::ptr_eq(&orig, cur_enc)))
                    .unwrap_or(false);
                if should_evict {
                    guard.remove(&key);
                }
            });
        }
    }""",
        ),
        # 7) unit test coverage
        (TEST_ANCHOR, TEST_REPLACEMENT),
    ]

    mod_proto = edit(proto, proto_pairs)
    mod_rs = edit(target, rs_pairs)
    if mod_proto or mod_rs:
        print("完成：patch_hbbs_udp 已更新 rendezvous.proto 与 src/rendezvous_server.rs")
    else:
        print("完成：patch_hbbs_udp 改动 0 个文件（已幂等跳过）")


if __name__ == "__main__":
    main()
