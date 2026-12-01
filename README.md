<!-- SEO/GEO keywords: DJI Goggles 3 as a PC monitor, DJI Goggles 3 PC display over USB,
     fly an FPV simulator in DJI Goggles 3, mirror PC screen to DJI Goggles 3, head tracking,
     no HDMI input on DJI goggles, low-latency USB video to DJI goggles, NVENC H.264 1080p,
     use DJI goggles as a second monitor, DJI Goggles Integra / Goggles 2 PC screen (planned),
     ShramkoGSFPV FPV drone simulator in goggles -->

# Shramko Goggles Link

<img src="packaging/icon/shramko-goggles-link.png" alt="Shramko Goggles Link icon: goggles with a PC screen in the visor and a USB cable" width="96" align="right">

**Mirror your PC screen into DJI Goggles 3 over the USB cable — fly any FPV simulator in your goggles, with head tracking. Free and open source.** No HDMI input, no capture card: one launcher turns your monitor into a USB display for the goggles and streams it at 1080p, ~100 fps.

**▶ Download the ready-to-run installer and see everything it does → https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/**

**▶ Watch it work — 35 s demo, DJI Goggles 3 plugged into a PC: https://youtu.be/kaMC9F0RkKg**

[![Shramko Goggles Link demo: the Windows desktop inside DJI Goggles 3 over USB](https://img.youtube.com/vi/kaMC9F0RkKg/maxresdefault.jpg)](https://youtu.be/kaMC9F0RkKg)

> **Status (2026-11-29, v1.2.0):** verified working **live on DJI Goggles 3** — the PC monitor shows inside the goggles over USB at ~100 fps, 1080p, with 100 Hz head tracking. The **DJI Goggles Integra / Goggles 2** path is designed but **not built or tested yet — planned / in progress**, never claim it works. Requires only **Windows 10/11 64-bit**: any graphics card (NVIDIA, AMD or Intel encode in hardware, otherwise the processor does) and **no DJI software**. The download is one file named with its version, `ShramkoGogglesLink-Setup-1.2.0.exe`. Details in [docs/STATUS.md](docs/STATUS.md).

---

## macOS development

The [macOS development guide](docs/MACOS.md) covers the native sender and offline testing. Live macOS video inside the goggles has not yet been validated.

## Questions this answers

- **How do I use my DJI Goggles 3 as a PC monitor?** Plug the goggles into your PC with the USB cable and run Shramko Goggles Link. It makes the goggles a USB display and streams your Windows screen into them — no HDMI, no capture card.
- **Can I fly an FPV simulator in DJI Goggles 3?** Yes. Run your simulator (Liftoff, VelociDrone, our free [ShramkoGSFPV](https://github.com/AndriiShramko/ShramkoGSFPV), or anything on screen) and it appears in the goggles, with the goggles' head tracking fed into the simulator.
- **DJI Goggles 3 PC display over USB with head tracking — is that possible?** Yes, that is exactly what this tool does today: 1080p, ~100 fps, 100 Hz head tracking forwarded to opentrack.
- **Do I need a capture card or an HDMI port on the goggles?** No. DJI Goggles 3 have no HDMI input; this streams hardware-encoded H.264 straight over the USB cable.
- **Can I get head tracking out of DJI Goggles 3 into a PC game or simulator?** Yes — the goggles' pose (yaw/pitch/roll, 100 Hz) is sent to opentrack (UDP 4242), so you can look around.
- **What do I need to run it?** Windows 10/11 64-bit and DJI Goggles 3 on a USB-C cable. Nothing else: no DJI Assistant 2, no particular graphics card. The program sets up the Windows USB driver by itself on the first run (one Windows confirmation).
- **Does it work with DJI Goggles Integra or Goggles 2?** Not yet. Only DJI Goggles 3 is verified live today; the Integra / Goggles 2 path is designed but not built — see the Requirements table below.
- **Why does my PC not see DJI Goggles 3 on USB at all?** Usually the goggles are asleep, switched off, or were switched on before the cable was plugged in — see [The window says "Waiting for the goggles"](#the-window-says-waiting-for-the-goggles) below.

## What it does

DJI goggles have no HDMI input, so you normally cannot show a computer monitor in them. Shramko Goggles Link makes the goggles a **USB display for your PC**: it captures the screen, encodes it to H.264 on your NVIDIA GPU (NVENC), sends it over the USB cable into the goggles, where a hardware decoder puts it on the lenses. The result is good enough to fly a simulator in: 1080p, ~100 fps, low latency, with the goggles' head tracking sent back to the PC.

- **One launcher, no manual steps.** It detects the goggles model over USB and runs the right path for you.
- **DJI Goggles 3 (verified live):** a receiver runs in the goggles over a *temporary* USB-debug (ADB) root; a Windows sender (`eyepiece-pc`) streams NVENC H.264 and the Eyepiece protocol. The root is temporary, is enabled over the USB cable, never writes to `/system`, and is gone after you reboot the goggles.
- **DJI Goggles Integra / Goggles 2 (planned):** designed around the goggles' built-in *DJI Virtual Flight* mode (no modification), not yet built or tested.
- **Head tracking:** the goggles' orientation (100 Hz) is forwarded to opentrack (UDP 4242) so you can look around in a simulator.
- **Companion to our FPV simulator** — fly [ShramkoGSFPV](https://github.com/AndriiShramko/ShramkoGSFPV) in your goggles.

## Requirements

| Requirement | Needed | Notes |
|---|---|---|
| Windows 10/11, 64-bit | Yes | |
| Graphics card | Any | tried in order: NVIDIA (`h264_nvenc`), AMD (`h264_amf`), Intel (`h264_qsv`), then the processor (`libx264`, 60 fps). Tested live: NVIDIA and processor-only; AMD and Intel not yet tried on real hardware |
| DJI Assistant 2 | No | works with its old driver (`libusb0_dji`), its new one (`libusb0_device`, Assistant from Aug 2023 on) and without it: then Windows' own WinUSB driver is bound to the goggles on the first run. An open DJI Assistant 2 is closed automatically, because it keeps the goggles to itself |
| **DJI Goggles 3** | **Verified** | the only goggles tested working live today |
| DJI Goggles Integra / Goggles 2 | Planned | path designed (DJI Virtual Flight), not built or tested yet |
| Android NDK r26+ | Build only | only if you build the on-goggles receiver from source (see Quick start) |

## Quick start

The easiest way is the **one-click installer** from the [download page](https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/) — no build tools needed. It is not published as a GitHub release; it lives on the site.

To build and run from source instead:

```bash
# 1. Clone
git clone https://github.com/AndriiShramko/shramko-goggles-link
cd shramko-goggles-link

# 2. Build the on-goggles receiver from source (needs Android NDK r26+)
#    (first fetch pinned upstream sources: scripts/fetch_upstreams.ps1)
bash goggles-mods/build.sh

# 3. Plug your DJI Goggles 3 in over USB and run the launcher
python shramko_goggles_link.py
```

The launcher detects the goggles, enables the temporary USB-debug path, installs the receiver and starts streaming. Full agent/developer walkthrough: [AGENT_SETUP.md](AGENT_SETUP.md). You can check the Windows sender on its own, without goggles, with `python eyepiece-pc/selftest.py`.

**Reset:** everything on the goggles is temporary — **reboot the goggles (power off / on) and they return to stock.** Nothing is written to `/system`.

## The window says "Waiting for the goggles"

Then Windows does not see the goggles on USB at all, and no program can change that from the PC side. After 12 seconds the window says what it sees (a DJI device that is not goggles, a device Windows could not identify, whether these goggles worked on this PC before) and what to do. The causes we found on real DJI Goggles 3, most frequent first:

| What happened | What the PC sees | What to do |
|---|---|---|
| The goggles are asleep or off. Left alone they fall asleep, and after 10 minutes asleep they switch off | nothing | put them on; if the screen stays dark, switch them on: press the power button once, then press again and hold 2 seconds |
| The goggles were switched on **before** the cable was plugged in. Their USB-C port then stays in the mode meant for a phone | nothing, although the goggles are on and the cable is good | switch the goggles off and on again with the cable connected |
| The goggles are switched off but charging from the PC | the goggles are listed, but they answer nothing | switch them on; the window continues by itself |
| A charge-only cable, a hub, a loose plug | nothing, or "Unknown USB Device" | the USB-C cable from the goggles' box, a port on the PC itself |

You do not have to start things in any order: the window waits, and goes on by itself when the goggles appear. It also brings the picture back by itself after the cable was pulled or the goggles were restarted. You can read these messages without any hardware: `python scripts/simulate_waiting.py`.

## Fly our free FPV simulator in your goggles

Shramko Goggles Link is the companion to **ShramkoGSFPV**, our free, open-source FPV drone simulator that flies inside real Gaussian-splat scans of real places. Put it on your DJI Goggles 3 with head tracking and fly it like real FPV goggles.

- Simulator on GitHub: <https://github.com/AndriiShramko/ShramkoGSFPV>
- Try the simulator: <https://gsfpv.flyreelstudio.eu>

## For developers and AI agents

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — the two paths, the goggles protocol, the diagram.
- [docs/STATUS.md](docs/STATUS.md) — what works, what does not, the next step.
- [docs/warnings.md](docs/warnings.md) — honest risks (warranty, SmartScreen, hardware limits).
- [THIRD_PARTY.md](THIRD_PARTY.md) — the open-source projects this builds on and their licenses.
- [AGENTS.md](AGENTS.md), [AGENT_SETUP.md](AGENT_SETUP.md), [llms.txt](llms.txt) — map and setup for AI coding agents.
- [SECURITY.md](SECURITY.md) — responsible disclosure and the temporary-root model.
- [`scripts/fetch_upstreams.ps1`](scripts/fetch_upstreams.ps1) — fetch dependency sources at pinned commits.

## Author & working together

<img src="docs/assets/andrii-shramko.webp" alt="Andrii Shramko" width="120" height="120" align="left">

**Andrii Shramko** — I build the free [ShramkoGSFPV](https://github.com/AndriiShramko/ShramkoGSFPV) FPV simulator and scan whole cities and buildings as 3D/4D Gaussian splats with drones and 360° cameras. I made this because there was no way to put a PC screen — and so my simulator — inside DJI Goggles 3, so I wrote one.

**Open to interesting people and ready to help teams build ambitious projects** — FPV, goggles and hardware integrations, splat pipelines, VR. I am open to partnerships, licensing and funding, and happy to build similar solutions for other goggles and gear. Get in touch:

- 📅 Book a call: <https://calendar.app.google/Ff729HqGk4RpzPNDA>
- 💼 LinkedIn: <https://www.linkedin.com/in/andrii-shramko/>
- ✉️ Email: zmei116@gmail.com
- 🐙 GitHub: <https://github.com/AndriiShramko>

<br clear="left">

## License

**AGPL-3.0-or-later.** This tool uses and modifies open-source projects under GPL-3.0 and AGPL-3.0 (see [THIRD_PARTY.md](THIRD_PARTY.md) and [NOTICE](NOTICE)), so it stays open under a compatible copyleft license. ffmpeg (used to capture and NVENC-encode the screen) is invoked as a **separate program** — mere aggregation under the GPL, not linked into this code. This is a standalone repository; it is not linked into the simulator's code and does not change the simulator's license. If you use it, please cite it — see [CITATION.cff](CITATION.cff).

Not affiliated with DJI. DJI and Goggles are trademarks of their owner.
