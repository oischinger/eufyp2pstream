# EufyP2PStream
A small project that provides an audio/video WebRTC stream from Eufy cameras that don't directly support RTSP.
Main goal of this addon is to allow blazing-fast activation of the video-stream on [Home Assistant](https://www.home-assistant.io). See [Example Use Cases](#example-use-cases)

# Howto install
The addon requires a few other addons to provide the live stream.

## Prerequisites
Install and configure the [Eufy Security WS Addon](https://github.com/bropat/hassio-eufy-security-ws).
Install the [go2RTC Addon](https://github.com/AlexxIT/go2rtc).

## Install this addon
Copy this directory to `/addons/eufyp2pstream` on your Home Assistant host and [install the addon](https://my.home-assistant.io/redirect/supervisor_addon/?addon=local_eufyp2pstream).

Open the [Addon's WebUI](https://my.home-assistant.io/redirect/supervisor_ingress/?addon=local_eufyp2pstream) and enjoy a camera stream with audio via WEBRTC.

## Setting up a camera in go2RTC

Go to the go2RTC WebUI and select `Config`. Add a stream using this example:

```yaml
streams:
  doorbell:
    - "exec:ffmpeg -hide_banner -loglevel error -f h264 -fpsprobesize 0 -probesize 32 -analyzeduration 0 -fflags +discardcorrupt+nobuffer -flags low_delay -i tcp://127.0.0.1:63336?timeout=100000000 -c:v copy -an -sn -dn -f nut -write_index 0 -#backchannel=0"
    - "exec:ffmpeg -hide_banner -loglevel error -f aac -probesize 32 -analyzeduration 0 -fflags +discardcorrupt+nobuffer -flags low_delay -i tcp://127.0.0.1:63337 -c:a libopus -application:a lowdelay -ar 48000 -ac 2 -vn -sn -dn -f nut -write_index 0 -#backchannel=0"
    - "exec:ffmpeg -fflags nobuffer -f nut -i pipe: -vn -sn -dn -c:a aac -b:a 24k -ar 16k -ac 2 -f adts tcp://127.0.0.1:63338#backchannel=1#format=nut#audio=pcma/8000#killsignal=15#killtimeout=3"
```

This example assumes the camera sends H.264 video and AAC audio. It starts three FFmpeg processes: one copies video from the add-on, one converts audio to Opus for WebRTC, and one sends talkback audio to the add-on. The video and audio entries disable backchannel discovery because talkback uses the separate third entry. The talkback entry explicitly requests PCMA at 8 kHz in a NUT container, then FFmpeg converts it to AAC/ADTS for the add-on. This matches current go2rtc backchannel framing; do not read this stdin as raw A-law.

These are `exec:` sources, so the FFmpeg options are passed directly in the command. Keep input format and probe options before `-i`; keep output codec and container options after it. Do not add `input_flags` or `output_flags` fragments to these commands.

The add-on listens on TCP ports `63336` (video), `63337` (audio), and `63338` (talkback), and publishes these ports through Home Assistant. The example uses `127.0.0.1`; this works only if that address from the go2rtc add-on can reach the published ports. If the add-ons use separate network namespaces, replace `127.0.0.1` with an address reachable from go2rtc, such as the Home Assistant host address. Keep the port numbers matched to the add-on configuration.

If the add-on logs report a different video or audio codec, update the corresponding FFmpeg input format after `-f` (for example, use `hevc` instead of `h264` for H.265 video). The `-f` format option must stay before its `-i` input URL. Keep `-c:v copy` to avoid re-encoding video; the audio command deliberately encodes AAC to Opus. Copying HEVC only works if the go2rtc/WebRTC client supports that codec; otherwise, configure a video transcode to H.264.

After saving the stream, restart or reload go2rtc. Check its FFmpeg logs: the video command should show `-f h264` before `-i` and `-c:v copy`; the audio command should show `-f aac` before `-i` and `-c:a libopus`. Check the add-on logs for a TCP client connection and the first video/audio media events if the stream does not start.

The stream key (`doorbell` above) is the name to use in the WebRTC card's `url` setting.

# References
This project is inspired by:

- [eufy_security Home Assistant Custom Component](https://github.com/fuatakgun/eufy_security)
- [go2RTC](https://github.com/AlexxIT/go2rtc)
- [Video Decoding in ioBroker.eusec](https://github.com/bropat/ioBroker.eusec/blob/0a15e1d125f4fd00144af66d57d8d738140ea619/src/lib/eufy-security/video.ts#L14-L65
)

# Example Use Cases

## Audio/Video Streaming with WebRTC card
With the [WebRTC Camera Custom Card](https://github.com/AlexxIT/WebRTC) you can show the camera stream on your lovelace dashboard. It ensures that the stream is only started when the card is visible. It makes sense to display it only on conditions (e.g. as part of a conditional card that pops up when your doorbell rings or when an input_boolean is on):

Install the [WebRTC Camera Custom Component](https://github.com/AlexxIT/WebRTC) and create a card as follows:

```
type: custom:webrtc-camera
url: doorbell               # Use the camera name from the go2RTC configuration
mode: webrtc                # For faster activation you can force it to use webrtc instead of auto-detection
style: 'video {aspect-ratio: 16/12; object-fit: fill;}' # Use this to ensure your lovelace layouts doesn't jump when the stream is activated 
```

## Talkback with WebRTC card
Append the following line to your webrtc-camera card in lovelace: `media: video,audio,microphone` to enable talkback. Note that your Home Assistant instance needs to use https with a valid certificate. Otherwise browsers will not allow microphone access.
