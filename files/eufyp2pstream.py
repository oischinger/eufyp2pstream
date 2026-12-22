from websocket import EufySecurityWebSocket
import aiohttp
import asyncio
import json
import socket
import select
import threading
import time
import sys
import signal
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from queue import Empty, Queue
from typing import Any, Optional, Tuple

RECV_CHUNK_SIZE = 8192  # Increased for better throughput
SOCKET_BUFFER_SIZE = 262144  # 256KB buffer for faster data transfer

video_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
audio_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
backchannel_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)


EVENT_CONFIGURATION: dict = {
    "livestream video data": {
        "name": "video_data",
        "value": "buffer",
        "type": "event",
    },
    "livestream audio data": {
        "name": "audio_data",
        "value": "buffer",
        "type": "event",
    },
}

START_P2P_LIVESTREAM_MESSAGE = {
    "messageId": "start_livestream",
    "command": "device.start_livestream",
    "serialNumber": None,
}

STOP_P2P_LIVESTREAM_MESSAGE = {
    "messageId": "stop_livestream",
    "command": "device.stop_livestream",
    "serialNumber": None,
}

START_TALKBACK = {
    "messageId": "start_talkback",
    "command": "device.start_talkback",
    "serialNumber": None,
}

SEND_TALKBACK_AUDIO_DATA = {
    "messageId": "talkback_audio_data",
    "command": "device.talkback_audio_data",
    "serialNumber": None,
    "buffer": None
}

STOP_TALKBACK = {
    "messageId": "stop_talkback",
    "command": "device.stop_talkback",
    "serialNumber": None,
}

SET_API_SCHEMA = {
    "messageId": "set_api_schema",
    "command": "set_api_schema",
    "schemaVersion": 13,
}


P2P_LIVESTREAMING_STATUS = "p2pLiveStreamingStatus"

START_LISTENING_MESSAGE = {"messageId": "start_listening", "command": "start_listening"}

TALKBACK_RESULT_MESSAGE = {"messageId": "talkback_audio_data", "errorCode": "device_talkback_not_running"}

DRIVER_CONNECT_MESSAGE = {"messageId": "driver_connect", "command": "driver.connect"}

run_event = threading.Event()

def exit_handler(signum, frame):
    print(f'Signal handler called with signal {signum}')
    run_event.set()

# Install signal handler
signal.signal(signal.SIGINT, exit_handler)
signal.signal(signal.SIGTERM, exit_handler)

class ClientAcceptThread(threading.Thread):
    def __init__(self, socket, run_event, name, connector, serialno):
        threading.Thread.__init__(self)
        self.socket = socket
        self.queues = []
        self.run_event = run_event
        self.name = name
        self.connector = connector
        self.serialno = serialno
        self.my_threads = []
        self.last_cleanup_time = 0
        self.ready_to_accept = threading.Event()  # Don't accept until data is ready
        self.skip_non_idr = self.name == "Video"
        print(f"[{self.name}] ClientAcceptThread initialized, skip_non_idr={self.skip_non_idr}")
        sys.stdout.flush()

    def update_threads(self):
        my_threads_before = len(self.my_threads)
        for thread in self.my_threads:
            if not thread.is_alive():
                self.queues.remove(thread.queue)
        self.my_threads = [t for t in self.my_threads if t.is_alive()]
        
        # Debounce the stop command - go2rtc/ffmpeg may probe and reconnect; avoid thrash
        current_time = time.time()
        if my_threads_before > 0 and len(self.my_threads) == 0:
            if self.last_cleanup_time == 0:
                self.last_cleanup_time = current_time
            elif current_time - self.last_cleanup_time >= 15.0:
                if self.name == "BackChannel":
                    print("All clients died (BackChannel): ", self.name)
                    sys.stdout.flush()
                else:
                    # Only stop from the Video side to avoid audio-probe disconnects killing the stream
                    if self.name == "Video":
                        print("All video clients gone. Stopping Stream (grace elapsed): ", self.name)
                        sys.stdout.flush()
                        # Stop the stream to save battery/bandwidth
                        self.connector.schedule_stop_livestream()
                self.last_cleanup_time = 0
        elif len(self.my_threads) > 0:
            self.last_cleanup_time = 0

    def run(self):
        print("Accepting connection for ", self.name)
        
        while not self.run_event.is_set():
            self.update_threads()

            sys.stdout.flush()
            try:
                readable, _, _ = select.select([self.socket], [], [], 1.0)
                if not readable:
                    continue

                client_sock, client_addr = self.socket.accept()
                print("New connection added: ", client_addr, " for ", self.name)
                sys.stdout.flush()
                self.connector.note_client_connected(self.name)

                if self.name == "BackChannel":
                    # Only manage talkback lifecycle when a client actually connects
                    self.connector.schedule_stop_talkback()
                    client_sock.setblocking(True)
                    # Optimize socket buffers for audio streaming
                    try:
                        client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_SIZE)
                        client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    print("[BACKCHANNEL] Starting BackChannel thread")
                    sys.stdout.flush()
                    thread = ClientRecvThread(client_sock, run_event, self.name, self.connector, self.serialno)
                    thread.start()
                else:
                    client_sock.setblocking(False)
                    # Optimize socket buffers for faster streaming
                    try:
                        client_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SOCKET_BUFFER_SIZE)
                        client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                    thread = ClientSendThread(client_sock, run_event, self.name, self.connector, self.serialno)
                    self.queues.append(thread.queue)
                    if self.name == "Video":
                        thread.skip_non_idr = True
                        # Re-enable accept thread's flag so we can detect IDR for this new thread
                        self.skip_non_idr = True
                        print(f"[Video] New client thread created with skip_non_idr=True, accept thread flag reset")
                        sys.stdout.flush()
                        # Try cached SPS/PPS immediately. If unavailable, wait only
                        # until the live stream supplies a complete decoder configuration.
                        primed = self.connector.prime_video_queue(thread.queue)
                        thread.skip_non_idr = not primed
                        self.skip_non_idr = not primed
                        print(f"[Video] New client primed={primed}, skip_non_idr={thread.skip_non_idr}")
                        sys.stdout.flush()
                    # Ensure livestream is running (idempotent due to debouncing)
                    self.connector.schedule_start_livestream()
                    self.my_threads.append(thread)
                    thread.start()
            except (socket.timeout, OSError):
                continue

class ClientSendThread(threading.Thread):
    def __init__(self, client_sock, run_event, name, connector, serialno):
        threading.Thread.__init__(self)
        self.client_sock = client_sock
        self.queue = Queue(30)  # Smaller queue for real-time streaming
        self.run_event = run_event
        self.name = name
        self.connector = connector
        self.serialno = serialno
        self._last_send_error_log = 0.0
        self._first_video_payload_logged = False
        self.skip_non_idr = False  # Will be set by connector if needed
        print(f"[{self.name}] ClientSendThread created, skip_non_idr={self.skip_non_idr}")
        sys.stdout.flush()

    def run(self):
        print("Thread running: ", self.name)
        sys.stdout.flush()

        try:
            pending_item = None
            while not self.run_event.is_set():
                if pending_item is None:
                    try:
                        pending_item = self.queue.get(timeout=1.0)
                    except Empty:
                        continue

                if self.run_event.is_set():
                    break

                ready_to_read, ready_to_write, in_error = \
                    select.select([], [self.client_sock], [self.client_sock], 1.0)
                if len(in_error):
                    print("Exception in socket", self.name)
                    sys.stdout.flush()
                    break
                if len(ready_to_write):
                    try:
                        if isinstance(pending_item, dict) and "data" in pending_item:
                            payload = pending_item["data"]
                        else:
                            payload = pending_item
                        self.client_sock.sendall(bytearray(payload))
                        if self.name == "Video" and not self._first_video_payload_logged:
                            self.connector.log_startup_milestone(
                                "first video payload sent to go2rtc",
                                "first_video_payload",
                            )
                            self._first_video_payload_logged = True
                        pending_item = None
                    except (BrokenPipeError, ConnectionResetError, OSError) as e:
                        now = time.time()
                        # go2rtc/ffmpeg often connects, probes, and disconnects quickly; avoid log spam
                        if now - self._last_send_error_log >= 5.0:
                            print(f"Send error on {self.name}: {e}")
                            sys.stdout.flush()
                            self._last_send_error_log = now
                        break
                else:
                    time.sleep(0.05)
        except socket.error as e:
            print("Connection lost", self.name, e)
            pass
        except socket.timeout:
            print("Timeout on socket for ", self.name)
            pass
        
        self._cleanup()

    def _cleanup(self):
        try:
            self.client_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.client_sock.close()
        except OSError:
            pass
        print("Thread stopping: ", self.name)
        sys.stdout.flush()

class ClientRecvThread(threading.Thread):
    def __init__(self, client_sock, run_event, name, connector, serialno):
        threading.Thread.__init__(self)
        self.client_sock = client_sock
        self.run_event = run_event
        self.name = name
        self.connector = connector
        self.serialno = serialno

    def run(self):
        print("[BACKCHANNEL] Thread started, attempting to start talkback")
        sys.stdout.flush()
        # Schedule start in event loop
        self.connector.schedule_start_talkback()
        
        try:
            curr_packet = bytearray() 
            no_data = 0
            total_bytes_received = 0
            packets_sent = 0
            
            while not self.run_event.is_set():
                try:
                    ready_to_read, ready_to_write, in_error = \
                        select.select([self.client_sock,], [], [self.client_sock], 1)
                    if len(in_error):
                        print("[BACKCHANNEL] Exception in socket")
                        sys.stdout.flush()
                        break
                    if len(ready_to_read):
                        data = self.client_sock.recv(RECV_CHUNK_SIZE)
                        if len(data) > 0:
                            curr_packet += bytearray(data)
                            total_bytes_received += len(data)
                            no_data = 0
                            
                            if packets_sent == 0:
                                print(f"[BACKCHANNEL] First data received! {len(data)} bytes")
                                sys.stdout.flush()

                            # TCP reads can split ADTS frames; send only complete frames
                            # because each buffer is forwarded as a separate talkback command.
                            while len(curr_packet) >= 7:
                                if curr_packet[0] != 0xFF or (curr_packet[1] & 0xF6) != 0xF0:
                                    sync_index = curr_packet.find(b"\xff", 1)
                                    if sync_index < 0:
                                        curr_packet.clear()
                                    else:
                                        del curr_packet[:sync_index]
                                    continue

                                header_length = 7 if curr_packet[1] & 0x01 else 9
                                frame_length = (
                                    ((curr_packet[3] & 0x03) << 11)
                                    | (curr_packet[4] << 3)
                                    | ((curr_packet[5] & 0xE0) >> 5)
                                )
                                if frame_length < header_length:
                                    del curr_packet[0]
                                    continue
                                if len(curr_packet) < frame_length:
                                    break

                                frame = bytes(curr_packet[:frame_length])
                                del curr_packet[:frame_length]
                                self.connector.schedule_send_talkback_data(list(frame))
                                packets_sent += 1
                                if packets_sent == 1 or packets_sent % 50 == 0:
                                    print(
                                        f"[BACKCHANNEL] Sent {packets_sent} complete AAC frames "
                                        f"({frame_length} bytes in latest frame, {total_bytes_received} bytes received)"
                                    )
                                    sys.stdout.flush()
                        else:
                            # Connection closed
                            print(f"[BACKCHANNEL] Connection closed by peer (total: {total_bytes_received} bytes, {packets_sent} packets)")
                            sys.stdout.flush()
                            break
                    else:
                        no_data += 1
                    
                    if no_data >= 30:  # 30 seconds with no data
                        print(f"[BACKCHANNEL] 30 seconds idle (total: {total_bytes_received} bytes, {packets_sent} packets)")
                        sys.stdout.flush()
                        # Don't break - keep connection alive for backchannel
                        no_data = 0
                except BlockingIOError:
                    pass
        except (socket.error, select.error) as e:
            print(f"[BACKCHANNEL] Connection error: {e}")
            sys.stdout.flush()
            pass
        except socket.timeout:
            print("[BACKCHANNEL] Socket timeout")
            sys.stdout.flush()
            pass
        
        print(f"[BACKCHANNEL] Thread stopping (total: {total_bytes_received} bytes, {packets_sent} packets)")
        sys.stdout.flush()
        self._cleanup()
        # Schedule stop in event loop
        self.connector.schedule_stop_talkback()

    def _cleanup(self):
        sys.stdout.flush()
        try:
            self.client_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.client_sock.close()
        except OSError:
            pass
        sys.stdout.flush()

class Connector:
    def __init__(self, run_event):
        video_sock.bind(("0.0.0.0", 63336))
        video_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        video_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        video_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_SIZE)
        video_sock.settimeout(0.5)  # Faster accept response
        video_sock.listen(32)  # Increased backlog for reconnect-heavy clients
        
        audio_sock.bind(("0.0.0.0", 63337))
        audio_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        audio_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        audio_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_SIZE)
        audio_sock.settimeout(0.5)  # Faster accept response
        audio_sock.listen(32)  # Increased backlog for reconnect-heavy clients
        
        backchannel_sock.bind(("0.0.0.0", 63338))
        backchannel_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        backchannel_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        backchannel_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        backchannel_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_BUFFER_SIZE)
        backchannel_sock.settimeout(0.5)  # Faster accept response
        backchannel_sock.listen(32)  # Increased backlog for reconnect-heavy clients
        
        self.ws = None
        self.run_event = run_event
        self.serialno = ""
        self.loop = None
        self.ws_closed_event: Optional[asyncio.Event] = None
        self.livestream_active = False
        self.livestream_starting = False
        self.talkback_active = False
        # IMPORTANT: create asyncio primitives only once we have a running loop (Py3.9 safety)
        self.livestream_lock: Optional[asyncio.Lock] = None
        self.talkback_lock: Optional[asyncio.Lock] = None
        self.last_livestream_start = 0
        self.livestream_start_retries = 0
        self.last_talkback_start = 0

        # Codec/cache for improving first-frame decode on new TCP clients
        self.video_codec: Optional[str] = None
        self.audio_codec: Optional[str] = None
        self._video_buffer_shape: Optional[str] = None  # "dict" or "list"
        self._video_parse_buffer = bytearray()
        self._last_vps: Optional[bytes] = None
        self._last_sps: Optional[bytes] = None
        self._last_pps: Optional[bytes] = None
        self._last_idr: Optional[bytes] = None
        
        # Command queues for thread-safe async communication
        self.command_queue = Queue()
        
        # WebSocket event timeout detection (detect stale connections)
        self.last_event_time = 0.0
        self.livestream_started_at = 0.0
        self.ws_event_timeout_seconds = 45
        self.last_livestream_restart = 0.0
        self.stall_recovery_attempts = 0
        self.stall_recovery_allowed_at = 0.0
        self.stall_recovery_cooldown_until = 0.0
        self.max_stall_recovery_attempts = 3
        self.stall_recovery_delays = (60.0, 120.0, 240.0)
        self.stall_recovery_cooldown_seconds = 300.0
        self.startup_log_lock = threading.Lock()
        self.startup_milestones: set[str] = set()
        
        # Event statistics for logging
        self.event_stats_video_count = 0
        self.event_stats_audio_count = 0
        self.event_stats_start_time = time.time()
        self.ws_monitor_task: Optional[asyncio.Task] = None
        self.stats_reporter_task: Optional[asyncio.Task] = None

    def stop(self):
        try:
            video_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            video_sock.close()
        except OSError:
            pass
        try:
            audio_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            audio_sock.close()
        except OSError:
            pass
        try:
            backchannel_sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            backchannel_sock.close()
        except OSError:
            pass

    def setWs(self, ws: EufySecurityWebSocket):
        self.ws = ws

    def set_loop(self, loop):
        self.loop = loop
        self._ensure_async_primitives()

    def _ensure_async_primitives(self) -> None:
        if self.ws_closed_event is None:
            self.ws_closed_event = asyncio.Event()
        if self.livestream_lock is None:
            self.livestream_lock = asyncio.Lock()
        if self.talkback_lock is None:
            self.talkback_lock = asyncio.Lock()

    def note_client_connected(self, name: str) -> None:
        with self.startup_log_lock:
            if not self.livestream_active and not self.livestream_starting and not self._has_livestream_clients():
                self.livestream_started_at = time.monotonic()
                self.startup_milestones.clear()
                self.livestream_start_retries = 0
        self.log_startup_milestone(
            f"{name} TCP client connected",
            f"{name.lower()}_tcp_connected",
        )

    def log_startup_milestone(self, label: str, key: str) -> None:
        with self.startup_log_lock:
            if key in self.startup_milestones:
                return
            self.startup_milestones.add(key)
            started_at = self.livestream_started_at
        if started_at:
            elapsed = time.monotonic() - started_at
            print(f"[STARTUP] {label} at +{elapsed:.3f}s")
        else:
            print(f"[STARTUP] {label} (no active start timer)")
        sys.stdout.flush()

    def _has_livestream_clients(self) -> bool:
        has_video_clients = hasattr(self, "video_thread") and bool(self.video_thread.queues)
        has_audio_clients = hasattr(self, "audio_thread") and bool(self.audio_thread.queues)
        return has_video_clients or has_audio_clients

    def _schedule_livestream_retry(self) -> None:
        if self.livestream_start_retries >= 2 or not self._has_livestream_clients():
            return
        self.livestream_start_retries += 1
        retry_number = self.livestream_start_retries
        print(f"[LIVESTREAM] Scheduling retry {retry_number}/2 after rejected START")
        sys.stdout.flush()
        asyncio.create_task(self._retry_livestream_start())

    async def _retry_livestream_start(self) -> None:
        await asyncio.sleep(1.0)
        if self.ws and not self.run_event.is_set() and self._has_livestream_clients():
            await self._start_livestream()

    # Thread-safe scheduling methods
    def schedule_start_livestream(self):
        if self.loop and not self.loop.is_closed() and not self.run_event.is_set():
            asyncio.run_coroutine_threadsafe(self._start_livestream(), self.loop)

    def schedule_stop_livestream(self):
        if self.loop and not self.loop.is_closed() and not self.run_event.is_set():
            asyncio.run_coroutine_threadsafe(self._stop_livestream(), self.loop)

    def schedule_start_talkback(self):
        if self.loop and not self.loop.is_closed() and not self.run_event.is_set():
            asyncio.run_coroutine_threadsafe(self._start_talkback(), self.loop)

    def schedule_stop_talkback(self):
        if self.loop and not self.loop.is_closed() and not self.run_event.is_set():
            asyncio.run_coroutine_threadsafe(self._stop_talkback(), self.loop)

    def schedule_send_talkback_data(self, data):
        if self.loop and not self.loop.is_closed() and not self.run_event.is_set():
            asyncio.run_coroutine_threadsafe(self._send_talkback_data(data), self.loop)

    def prime_video_queue(self, queue: Queue) -> bool:
        """Send cached decoder configuration to a new video consumer.

        Returns True once SPS/PPS (H.264) or VPS/SPS/PPS (H.265) are complete.
        The latest cached IDR is appended when available.
        """
        codec = (self.video_codec or "").lower()

        parts: list[bytes] = []
        if "h265" in codec or "hevc" in codec:
            if not (self._last_vps and self._last_sps and self._last_pps):
                return False
            parts.extend([self._last_vps, self._last_sps, self._last_pps])
        else:
            if not (self._last_sps and self._last_pps):
                return False
            parts.extend([self._last_sps, self._last_pps])

        if self._last_idr:
            parts.append(self._last_idr)

        preamble = b"".join(parts)
        try:
            if self._video_buffer_shape == "list":
                queue.put_nowait(list(preamble))
            else:
                queue.put_nowait({"data": list(preamble)})
            return True
        except Exception:
            return False

    def _extract_buffer_bytes(self, event_value: Any) -> Tuple[Optional[bytes], Optional[str]]:
        if isinstance(event_value, dict) and "data" in event_value and isinstance(event_value["data"], list):
            return bytes(event_value["data"]), "dict"
        if isinstance(event_value, list):
            return bytes(event_value), "list"
        return None, None

    @staticmethod
    def _find_start_codes(data: bytes) -> list[Tuple[int, int]]:
        """Return list of (index, length) for Annex-B start codes."""
        out: list[Tuple[int, int]] = []
        i = 0
        n = len(data)
        while i + 3 < n:
            if data[i] == 0 and data[i + 1] == 0:
                if data[i + 2] == 1:
                    out.append((i, 3))
                    i += 3
                    continue
                if i + 3 < n and data[i + 2] == 0 and data[i + 3] == 1:
                    out.append((i, 4))
                    i += 4
                    continue
            i += 1
        return out

    def _is_idr_frame(self, chunk: bytes) -> bool:
        """Check if chunk contains any IDR (keyframe) NAL unit."""
        if not self.video_codec:
            return False
        codec_l = self.video_codec.lower()
        starts = self._find_start_codes(chunk)
        if len(starts) < 1:
            return False
        
        # Check ALL NAL units in the chunk, not just the first one
        for (idx, sc_len), next_start in zip(starts, starts[1:] + [(len(chunk), 0)]):
            if idx + sc_len + 1 > len(chunk):
                continue
            header = chunk[idx + sc_len]
            if "h265" in codec_l or "hevc" in codec_l:
                nal_type = (header >> 1) & 0x3F
                if nal_type in (19, 20):
                    print(f"[IDR] HEVC IDR frame found (NAL type {nal_type})")
                    sys.stdout.flush()
                    return True
            else:
                nal_type = header & 0x1F
                if nal_type == 5:
                    print(f"[IDR] H.264 IDR frame found (NAL type 5)")
                    sys.stdout.flush()
                    return True
        
        # No IDR found, log what we saw
        nal_types = []
        for (idx, sc_len) in starts[:3]:  # Log first 3 NALs
            if idx + sc_len + 1 <= len(chunk):
                header = chunk[idx + sc_len]
                if "h265" in codec_l or "hevc" in codec_l:
                    nal_type = (header >> 1) & 0x3F
                else:
                    nal_type = header & 0x1F
                nal_types.append(nal_type)
        return False

    def _update_video_codec_cache(self, chunk: bytes, codec: Optional[str]) -> None:
        if codec and not self.video_codec:
            self.video_codec = codec
            print(f"Video codec detected: {codec}")
            sys.stdout.flush()

        # Keep a rolling buffer so we can detect SPS/PPS/VPS even if split across frames
        if self.video_codec:
            codec_l = self.video_codec.lower()
            if ("h265" in codec_l or "hevc" in codec_l) and self._last_vps and self._last_sps and self._last_pps and self._last_idr:
                return
            if not ("h265" in codec_l or "hevc" in codec_l) and self._last_sps and self._last_pps and self._last_idr:
                return

        self._video_parse_buffer.extend(chunk)
        if len(self._video_parse_buffer) > 512 * 1024:
            # Keep the tail; parameter sets repeat periodically and are small
            self._video_parse_buffer = self._video_parse_buffer[-128 * 1024 :]

        buf = bytes(self._video_parse_buffer)
        starts = self._find_start_codes(buf)
        if len(starts) < 2:
            return

        # Parse complete NAL units (between two start codes). Leave remainder for next time.
        for (idx, sc_len), (next_idx, _next_len) in zip(starts, starts[1:]):
            nal = buf[idx:next_idx]
            if len(nal) <= sc_len:
                continue
            header = nal[sc_len]
            codec_l = (self.video_codec or "").lower()
            if "h265" in codec_l or "hevc" in codec_l:
                nal_type = (header >> 1) & 0x3F
                if nal_type == 32:
                    self._last_vps = nal
                elif nal_type == 33:
                    self._last_sps = nal
                elif nal_type == 34:
                    self._last_pps = nal
                elif nal_type in (19, 20):
                    self._last_idr = nal
            else:
                nal_type = header & 0x1F
                if nal_type == 7:
                    self._last_sps = nal
                elif nal_type == 8:
                    self._last_pps = nal
                elif nal_type == 5:
                    self._last_idr = nal

        # Keep unparsed remainder starting at the last start code
        last_start_idx, _ = starts[-1]
        self._video_parse_buffer = bytearray(buf[last_start_idx:])

    # Async methods with state management
    async def _start_livestream(self):
        if not self.ws or not self.serialno:
            print(f"[LIVESTREAM] Cannot start: ws={self.ws is not None}, serial={self.serialno}")
            sys.stdout.flush()
            return
        self._ensure_async_primitives()
        assert self.livestream_lock is not None

        async with self.livestream_lock:
            current_time = time.monotonic()
            # Debounce - don't start if we recently started
            if self.livestream_active or self.livestream_starting or (current_time - self.last_livestream_start) < 0.25:
                print(f"[LIVESTREAM] Start debounced (active={self.livestream_active})")
                sys.stdout.flush()
                return
            
            self.livestream_active = True
            self.livestream_starting = True
            self.last_livestream_start = current_time
            if not self.livestream_started_at:
                with self.startup_log_lock:
                    if not self.livestream_started_at:
                        self.livestream_started_at = current_time
            msg = START_P2P_LIVESTREAM_MESSAGE.copy()
            msg["serialNumber"] = self.serialno
            try:
                print(f"[LIVESTREAM] Sending START command for {self.serialno}")
                sys.stdout.flush()
                await self.ws.send_message(json.dumps(msg))
                print(f"[LIVESTREAM] START command sent successfully")
                sys.stdout.flush()
                self.log_startup_milestone("START command sent", "start_command_sent")
            except Exception as e:
                print(f"[LIVESTREAM] Error starting livestream: {e}")
                sys.stdout.flush()
                self.livestream_active = False
                self.livestream_starting = False
                self._schedule_livestream_retry()

    async def _stop_livestream(self):
        if not self.ws or not self.serialno:
            print(f"[LIVESTREAM] Cannot stop: ws={self.ws is not None}, serial={self.serialno}")
            sys.stdout.flush()
            return
        self._ensure_async_primitives()
        assert self.livestream_lock is not None

        async with self.livestream_lock:
            if not self.livestream_active:
                print(f"[LIVESTREAM] Stop skipped (not active)")
                sys.stdout.flush()
                return
            
            self.livestream_active = False
            self.livestream_starting = False
            msg = STOP_P2P_LIVESTREAM_MESSAGE.copy()
            msg["serialNumber"] = self.serialno
            try:
                print(f"[LIVESTREAM] Sending STOP command for {self.serialno}")
                sys.stdout.flush()
                await self.ws.send_message(json.dumps(msg))
                print(f"[LIVESTREAM] STOP command sent successfully")
                sys.stdout.flush()
                with self.startup_log_lock:
                    self.livestream_started_at = 0.0
                    self.startup_milestones.clear()
                self.livestream_start_retries = 0
            except Exception as e:
                print(f"[LIVESTREAM] Error stopping livestream: {e}")
                sys.stdout.flush()

    async def _start_talkback(self):
        if not self.ws or not self.serialno:
            print("[BACKCHANNEL] Cannot start talkback - no websocket or serial number")
            sys.stdout.flush()
            return
        
        self._ensure_async_primitives()
        assert self.talkback_lock is not None

        async with self.talkback_lock:
            current_time = time.time()
            if self.talkback_active:
                print("[BACKCHANNEL] Talkback already active")
                sys.stdout.flush()
                return
            if (current_time - self.last_talkback_start) < 1.0:
                print(f"[BACKCHANNEL] Talkback debounced (too soon: {current_time - self.last_talkback_start:.2f}s ago)")
                sys.stdout.flush()
                return
            
            self.talkback_active = True
            self.last_talkback_start = current_time
            msg = START_TALKBACK.copy()
            msg["serialNumber"] = self.serialno
            try:
                print(f"[BACKCHANNEL] Sending START_TALKBACK command to {self.serialno}")
                sys.stdout.flush()
                await self.ws.send_message(json.dumps(msg))
                print("[BACKCHANNEL] Talkback start command sent successfully")
                sys.stdout.flush()
            except Exception as e:
                print(f"[BACKCHANNEL] Error starting talkback: {e}")
                sys.stdout.flush()
                self.talkback_active = False

    async def _stop_talkback(self):
        if not self.ws or not self.serialno:
            print("[BACKCHANNEL] Cannot stop talkback - no websocket or serial number")
            sys.stdout.flush()
            return
        
        self._ensure_async_primitives()
        assert self.talkback_lock is not None

        async with self.talkback_lock:
            if not self.talkback_active:
                print("[BACKCHANNEL] Talkback not active, skip stop")
                sys.stdout.flush()
                return
            
            self.talkback_active = False
            msg = STOP_TALKBACK.copy()
            msg["serialNumber"] = self.serialno
            try:
                print(f"[BACKCHANNEL] Sending STOP_TALKBACK command to {self.serialno}")
                sys.stdout.flush()
                await self.ws.send_message(json.dumps(msg))
                print("[BACKCHANNEL] Talkback stop command sent successfully")
                sys.stdout.flush()
            except Exception as e:
                print(f"[BACKCHANNEL] Error stopping talkback: {e}")
                sys.stdout.flush()

    async def _send_talkback_data(self, data):
        if not self.ws or not self.serialno:
            print("[BACKCHANNEL] Cannot send data - no websocket or serial number")
            sys.stdout.flush()
            return
        
        if not self.talkback_active:
            print("[BACKCHANNEL] Cannot send data - talkback not active")
            sys.stdout.flush()
            return
        
        msg = SEND_TALKBACK_AUDIO_DATA.copy()
        msg["serialNumber"] = self.serialno
        msg["buffer"] = data
        try:
            await self.ws.send_message(json.dumps(msg))
        except Exception as e:
            print(f"[BACKCHANNEL] Error sending talkback data ({len(data)} bytes): {e}")
            sys.stdout.flush()

    async def on_open(self):
        print(f"[WS_LIFECYCLE] WebSocket connection opened; serial={self.serialno}")
        sys.stdout.flush()
        if self.ws_closed_event is not None:
            self.ws_closed_event.clear()

    async def on_close(self):
        video_clients = hasattr(self, "video_thread") and self.video_thread and len(self.video_thread.queues)
        audio_clients = hasattr(self, "audio_thread") and self.audio_thread and len(self.audio_thread.queues)
        print(f"[WS_LIFECYCLE] WebSocket connection closed; serial={self.serialno}, video_clients={video_clients}, audio_clients={audio_clients}")
        sys.stdout.flush()
        # Do not terminate the whole add-on; allow reconnect loop to recover.
        self.ws = None
        self._ensure_async_primitives()
        assert self.livestream_lock is not None
        assert self.talkback_lock is not None
        async with self.livestream_lock:
            self.livestream_active = False
        async with self.talkback_lock:
            self.talkback_active = False
        try:
            if hasattr(self, "video_thread"):
                self.video_thread.ready_to_accept.clear()
            if hasattr(self, "audio_thread"):
                self.audio_thread.ready_to_accept.clear()
        except Exception:
            pass
        if self.ws_closed_event is not None:
            self.ws_closed_event.set()

    async def on_error(self, message):
        print(f" on_error - executed - {message}")
        sys.stdout.flush()

    async def on_message(self, message):
        payload = message.json()
        message_type: str = payload["type"]
        
        if message_type == "result":
            message_id = payload["messageId"]
            if message_id != SEND_TALKBACK_AUDIO_DATA["messageId"]:
                print(f"[WS_RX] Result message: {message_id}")
                sys.stdout.flush()
            
            if message_id == START_LISTENING_MESSAGE["messageId"]:
                message_result = payload[message_type]
                states = message_result["state"]
                # `devices` can be an array of strings (serial numbers) or full device objects
                devices = states.get("devices") or []
                for dev in devices:
                    if isinstance(dev, str):
                        self.serialno = dev
                    elif isinstance(dev, dict) and "serialNumber" in dev:
                        self.serialno = dev["serialNumber"]

                # Create the TCP accept threads once. On websocket reconnect, just refresh serialno.
                if not hasattr(self, "video_thread") or not self.video_thread.is_alive():
                    self.video_thread = ClientAcceptThread(video_sock, run_event, "Video", self, self.serialno)
                    self.audio_thread = ClientAcceptThread(audio_sock, run_event, "Audio", self, self.serialno)
                    self.backchannel_thread = ClientAcceptThread(backchannel_sock, run_event, "BackChannel", self, self.serialno)
                    self.audio_thread.start()
                    self.video_thread.start()
                    self.backchannel_thread.start()
                else:
                    try:
                        self.video_thread.serialno = self.serialno
                        self.audio_thread.serialno = self.serialno
                        self.backchannel_thread.serialno = self.serialno
                    except Exception:
                        pass

                # If the serial becomes available after a client already connected,
                # trigger livestream start so the connection can receive video data.
                if self.serialno and hasattr(self, "video_thread") and len(self.video_thread.queues) > 0:
                    self.schedule_start_livestream()
            
            # Update state based on responses
            if message_id == "start_livestream":
                if payload.get("success"):
                    self._ensure_async_primitives()
                    assert self.livestream_lock is not None
                    async with self.livestream_lock:
                        self.livestream_active = True
                        self.livestream_starting = False
                        self.livestream_start_retries = 0
                    self.log_startup_milestone("START accepted by websocket service", "start_accepted")
                else:
                    self._ensure_async_primitives()
                    assert self.livestream_lock is not None
                    async with self.livestream_lock:
                        self.livestream_active = False
                        self.livestream_starting = False
                    print(f"[LIVESTREAM] START rejected: {payload}")
                    sys.stdout.flush()
                    self._schedule_livestream_retry()
            elif message_id == "stop_livestream":
                if payload.get("success"):
                    self._ensure_async_primitives()
                    assert self.livestream_lock is not None
                    async with self.livestream_lock:
                        self.livestream_active = False
                        self.livestream_starting = False
                    with self.startup_log_lock:
                        self.livestream_started_at = 0.0
                        self.startup_milestones.clear()
                    self.livestream_start_retries = 0
            elif message_id == "start_talkback":
                if payload.get("success"):
                    self._ensure_async_primitives()
                    assert self.talkback_lock is not None
                    async with self.talkback_lock:
                        self.talkback_active = True
                    print("[BACKCHANNEL] Camera confirmed talkback started")
                    sys.stdout.flush()
                else:
                    print(f"[BACKCHANNEL] Camera rejected talkback start: {payload}")
                    sys.stdout.flush()
            elif message_id == "stop_talkback":
                if payload.get("success"):
                    self._ensure_async_primitives()
                    assert self.talkback_lock is not None
                    async with self.talkback_lock:
                        self.talkback_active = False
                    print("[BACKCHANNEL] Camera confirmed talkback stopped")
                    sys.stdout.flush()
            
            if message_id == TALKBACK_RESULT_MESSAGE["messageId"] and "errorCode" in payload:
                error_code = payload["errorCode"]
                if error_code == "device_talkback_not_running":
                    await self._start_talkback()

        if message_type == "event":
            message = payload[message_type]
            event_type = message["event"]
            
            # Count streaming events but don't log each one to reduce spam
            if event_type == "livestream video data":
                self.event_stats_video_count += 1
            elif event_type == "livestream audio data":
                self.event_stats_audio_count += 1
            else:
                # Log non-streaming events for debugging
                print(f"[WS_RX] Event: {event_type}")
                sys.stdout.flush()
            
            if message["event"] == "livestream audio data":
                self._update_event_timestamp()
                self.log_startup_milestone("first audio media received", "first_audio_media")
                # Signal that audio data is flowing - ready to accept connections
                if not self.audio_thread.ready_to_accept.is_set():
                    self.audio_thread.ready_to_accept.set()
                    print("Audio data flowing - accepting connections")

                # Log codec once (useful for go2rtc/ffmpeg config)
                try:
                    meta = message.get("metadata") or {}
                    codec = meta.get("audioCodec") if isinstance(meta, dict) else None
                    if codec and not self.audio_codec:
                        self.audio_codec = codec
                        print(f"Audio codec detected: {codec}")
                        sys.stdout.flush()
                except Exception:
                    pass
                
                event_value = message[EVENT_CONFIGURATION[event_type]["value"]]
                event_data_type = EVENT_CONFIGURATION[event_type]["type"]
                if event_data_type == "event":
                    for queue in self.audio_thread.queues:
                        # Aggressive dropping for real-time: keep queue small
                        while queue.qsize() > 5:  # Keep only ~0.5s of audio buffered
                            try:
                                queue.get(False)
                            except:
                                break
                        try:
                            queue.put(event_value, block=False)
                        except:
                            pass
            
            if message["event"] == "livestream video data":
                self._update_event_timestamp()
                self.log_startup_milestone("first video media received", "first_video_media")
                # Signal that video data is flowing - ready to accept connections
                if not self.video_thread.ready_to_accept.is_set():
                    self.video_thread.ready_to_accept.set()
                    print("Video data flowing - accepting connections")

                # Cache codec parameter sets / keyframe to help new consumers start
                try:
                    meta = message.get("metadata") or {}
                    codec = meta.get("videoCodec") if isinstance(meta, dict) else None
                    event_value = message[EVENT_CONFIGURATION[event_type]["value"]]
                    chunk, shape = self._extract_buffer_bytes(event_value)
                    is_idr = False
                    if shape and not self._video_buffer_shape:
                        self._video_buffer_shape = shape
                    if chunk:
                        self._update_video_codec_cache(chunk, codec)
                        is_idr = self._is_idr_frame(chunk)
                        if is_idr:
                            self.log_startup_milestone("first video IDR received", "first_video_idr")

                        # Once decoder parameters are complete, waiting clients no
                        # longer need to wait for a future camera IDR interval.
                        for thread in self.video_thread.my_threads:
                            if thread.skip_non_idr:
                                if self.prime_video_queue(thread.queue):
                                    thread.skip_non_idr = False
                                    print("[VIDEO] Waiting client primed from live SPS/PPS")
                                    sys.stdout.flush()

                        if is_idr:
                            # Check if any thread is still waiting for an IDR
                            any_waiting = any(thread.skip_non_idr for thread in self.video_thread.my_threads)
                            if any_waiting:
                                print(f"[VIDEO] First IDR detected, enabling frame distribution for all threads")
                                sys.stdout.flush()
                                # Update all threads' skip flags
                                for thread in self.video_thread.my_threads:
                                    thread.skip_non_idr = False
                            # Also reset the accept thread's flag so new connections don't skip
                            self.video_thread.skip_non_idr = False
                except Exception as e:
                    print(f"[VIDEO] Error in video frame processing: {e}")
                    import traceback
                    traceback.print_exc()
                    sys.stdout.flush()
                
                event_value = message[EVENT_CONFIGURATION[event_type]["value"]]
                event_data_type = EVENT_CONFIGURATION[event_type]["type"]
                if event_data_type == "event":
                    video_threads_count = len(self.video_thread.my_threads)
                    skipped_count = 0
                    sent_count = 0
                    for thread in self.video_thread.my_threads:
                        if thread.skip_non_idr and not is_idr:
                            skipped_count += 1
                            continue
                        # Aggressive dropping for real-time: keep only latest frames
                        while thread.queue.qsize() > 3:  # Keep only ~0.2s of video buffered
                            try:
                                thread.queue.get(False)
                            except:
                                break
                        try:
                            thread.queue.put(event_value, block=False)
                            sent_count += 1
                        except:
                            pass
            
            if message["event"] == "livestream error":
                print("Livestream Error - recovery will use stalled-stream backoff")
                sys.stdout.flush()
                self._ensure_async_primitives()
                assert self.livestream_lock is not None
                async with self.livestream_lock:
                    self.livestream_active = False
                    self.livestream_starting = False
                    # Trigger the health monitor's timeout path without bypassing
                    # its retry limit and cooldown.
                    self.last_event_time = time.monotonic() - self.ws_event_timeout_seconds
                    self.livestream_started_at = 0.0
                    try:
                        if hasattr(self, "video_thread") and self.video_thread:
                            self.video_thread.ready_to_accept.clear()
                    except Exception as e:
                        print(f"Error clearing video_thread flag: {e}")
                        sys.stdout.flush()
                    try:
                        if hasattr(self, "audio_thread") and self.audio_thread:
                            self.audio_thread.ready_to_accept.clear()
                    except Exception as e:
                        print(f"Error clearing audio_thread flag: {e}")
                        sys.stdout.flush()
                # Wait a bit before restarting
                await asyncio.sleep(1.5)
                # Only restart if clients are still connected
                try:
                    if self.ws and hasattr(self, "video_thread") and self.video_thread and len(self.video_thread.queues) > 0:
                        await self._start_livestream()
                except Exception as e:
                    print(f"Error restarting livestream after error: {e}")
                    sys.stdout.flush()

    def _update_event_timestamp(self):
        self.last_event_time = time.monotonic()
        if self.stall_recovery_attempts or self.stall_recovery_cooldown_until:
            print("[WS_MONITOR] Media recovered; resetting stalled-stream recovery state")
            sys.stdout.flush()
            self.stall_recovery_attempts = 0
            self.stall_recovery_allowed_at = 0.0
            self.stall_recovery_cooldown_until = 0.0

    async def _report_event_statistics(self) -> None:
        while not self.run_event.is_set():
            await asyncio.sleep(30)
            elapsed = time.time() - self.event_stats_start_time
            video_rate = self.event_stats_video_count / elapsed if elapsed > 0 else 0
            audio_rate = self.event_stats_audio_count / elapsed if elapsed > 0 else 0
            print(f"[WS_STATS] {self.event_stats_video_count} video frames ({video_rate:.1f}/s), {self.event_stats_audio_count} audio frames ({audio_rate:.1f}/s) in {elapsed:.0f}s")
            sys.stdout.flush()
            self.event_stats_video_count = 0
            self.event_stats_audio_count = 0
            self.event_stats_start_time = time.time()

    async def _monitor_websocket_health(self) -> None:
        while not self.run_event.is_set():
            await asyncio.sleep(5)

            if hasattr(self, "video_thread") and self.video_thread:
                self.video_thread.update_threads()
            if hasattr(self, "audio_thread") and self.audio_thread:
                self.audio_thread.update_threads()

            has_video_clients = hasattr(self, "video_thread") and self.video_thread and len(self.video_thread.queues) > 0
            has_audio_clients = hasattr(self, "audio_thread") and self.audio_thread and len(self.audio_thread.queues) > 0
            latest_activity = max(self.last_event_time, self.livestream_started_at)
            time_since_media = time.monotonic() - latest_activity if latest_activity else 0.0

            if (has_video_clients or has_audio_clients) and time_since_media > self.ws_event_timeout_seconds:
                now = time.monotonic()
                if now < self.stall_recovery_cooldown_until:
                    continue

                if self.stall_recovery_attempts >= self.max_stall_recovery_attempts:
                    print(
                        f"[WS_MONITOR] Stalled stream did not recover after "
                        f"{self.stall_recovery_attempts} attempts; stopping and cooling down "
                        f"for {self.stall_recovery_cooldown_seconds:.0f}s"
                    )
                    sys.stdout.flush()
                    self.stall_recovery_cooldown_until = now + self.stall_recovery_cooldown_seconds
                    self.stall_recovery_allowed_at = self.stall_recovery_cooldown_until
                    self.stall_recovery_attempts = 0
                    await self._stop_livestream()
                    self.last_event_time = now
                    self.livestream_started_at = now
                    continue

                if now < self.stall_recovery_allowed_at:
                    continue

                attempt = self.stall_recovery_attempts + 1
                delay_after_restart = self.stall_recovery_delays[attempt - 1]
                print(
                    f"[WS_MONITOR] No media events for {time_since_media:.1f}s; "
                    f"restarting livestream (attempt {attempt}/{self.max_stall_recovery_attempts})"
                )
                sys.stdout.flush()
                self.last_livestream_restart = now
                self.stall_recovery_attempts = attempt

                try:
                    await self._stop_livestream()
                    # Avoid repeatedly hammering a rejected/stuck P2P session.
                    await asyncio.sleep(5.0)
                    if self.run_event.is_set():
                        continue
                    self.last_livestream_start = 0
                    self.livestream_active = False
                    self.livestream_starting = False
                    await self._start_livestream()
                    self.livestream_started_at = time.monotonic()
                    self.last_event_time = self.livestream_started_at
                    self.stall_recovery_allowed_at = time.monotonic() + delay_after_restart
                except Exception as e:
                    print(f"[WS_MONITOR] Livestream restart failed: {e}")
                    sys.stdout.flush()
                    self.stall_recovery_allowed_at = time.monotonic() + delay_after_restart

# Websocket connector
c = Connector(run_event)

async def init_websocket() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Missing argument: expected websocket access token / API key as argv[1]")

    c.set_loop(asyncio.get_running_loop())

    # Reconnect loop: keeps TCP ports open and recovers from transient ws/server restarts
    backoff_s = 1.0
    async with aiohttp.ClientSession() as session:
        while not run_event.is_set():
            print(f"[WS_INIT] Attempting WebSocket connection (backoff: {backoff_s:.1f}s)...")
            sys.stdout.flush()
            ws: EufySecurityWebSocket = EufySecurityWebSocket(
                "402f1039-eufy-security-ws",
                sys.argv[1],
                session,
                c.on_open,
                c.on_message,
                c.on_close,
                c.on_error,
            )
            c.setWs(ws)
            if c.ws_closed_event is not None:
                c.ws_closed_event.clear()

            try:
                await ws.connect()
                print("[WS_INIT] WebSocket connected successfully")
                sys.stdout.flush()
                
                # Reset event timestamp on successful connection
                c.last_event_time = time.monotonic()
                
                # Start the event monitor (will detect stale connections)
                if c.ws_monitor_task is None or c.ws_monitor_task.done():
                    c.ws_monitor_task = asyncio.create_task(c._monitor_websocket_health())
                    print("[WS_INIT] Event monitor task started")
                    sys.stdout.flush()
                
                # Start the statistics reporter
                if c.stats_reporter_task is None or c.stats_reporter_task.done():
                    c.stats_reporter_task = asyncio.create_task(c._report_event_statistics())
                    print("[WS_INIT] Statistics reporter task started")
                    sys.stdout.flush()

                # Prefer setting schema before listening so server formats events accordingly
                await ws.send_message(json.dumps(SET_API_SCHEMA))
                await ws.send_message(json.dumps(START_LISTENING_MESSAGE))
                await ws.send_message(json.dumps(DRIVER_CONNECT_MESSAGE))
                print("[WS_INIT] Initialization messages sent")
                sys.stdout.flush()

                backoff_s = 1.0

                print("[WS_INIT] Waiting for websocket close event or stop signal")
                sys.stdout.flush()
                # Wait until websocket closes (callback sets the event) or we are asked to stop
                if c.ws_closed_event is not None:
                    while not c.ws_closed_event.is_set() and not run_event.is_set():
                        await asyncio.sleep(0.2)
                    print("[WS_INIT] Websocket close event received")
                    sys.stdout.flush()
                else:
                    # Fallback; should not normally happen
                    while not run_event.is_set():
                        await asyncio.sleep(1)
            except Exception as ex:
                print(f"[WS_INIT] WebSocket error: {ex}")
                sys.stdout.flush()
            finally:
                # Cancel monitor task
                if c.ws_monitor_task and not c.ws_monitor_task.done():
                    c.ws_monitor_task.cancel()
                    try:
                        await c.ws_monitor_task
                    except asyncio.CancelledError:
                        pass
                    c.ws_monitor_task = None
                
                # Cancel statistics reporter task
                if c.stats_reporter_task and not c.stats_reporter_task.done():
                    c.stats_reporter_task.cancel()
                    try:
                        await c.stats_reporter_task
                    except asyncio.CancelledError:
                        pass
                    c.stats_reporter_task = None
                
                c.setWs(None)

            if run_event.is_set():
                break
            print(f"[WS_INIT] Reconnecting in {backoff_s:.1f}s...")
            sys.stdout.flush()
            await asyncio.sleep(backoff_s)
            backoff_s = min(backoff_s * 2.0, 30.0)

    print("Cleaning up...")
    sys.stdout.flush()
    c.stop()


if __name__ == "__main__":
    try:
        asyncio.run(init_websocket())
    except KeyboardInterrupt:
        print("Interrupted by user")
