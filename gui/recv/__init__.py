"""Goggles -> PC: receive the DJI Goggles 3 liveview in the program window.

Part of Shramko Goggles Link (AGPL-3.0-or-later).

With the goggles on *OTG Wired Connection to Computer* they appear as a RNDIS network adapter (this PC
192.168.60.1, the goggles 192.168.60.2:9003) and stream H.264 Annex-B over UDP. The modules here:

    live_protocol  the UDP session layer (port of goggle-3-liveview, knpuma, MIT; notice in
                   goggle-3-liveview-LICENSE.txt next to it). tools/goggles-recv/recv.py imports it from here.
    h264           Annex-B helpers: NAL units, pictures in a unit, the size in an SPS
    source         where the units come from: the Source interface and the UDP liveview source
    preview        ffmpeg decodes the units to MJPEG for the window (/recv/live.mjpg), never waited for
    record         the raw .h264 while recording, remuxed by copy to .mp4 on stop
    rawwriter      one writer thread per recording: the disk is never waited on; the unwritten backlog is
                   bounded and counted process-wide (slow or stuck storage)
    session        ReceiveSession: the background receiver, its phases and stats
    netsetup       the goggles' network adapter on Windows: its state and the one elevated setup step
    api            ReceiveApi, the window's `receive` namespace (gui/jsapi.py ReceiveApi is the contract)

Nothing here imports pywebview or touches USB or adb; the only thing sent to the goggles is the stream request and
the acknowledgements of the UDP protocol.
"""
