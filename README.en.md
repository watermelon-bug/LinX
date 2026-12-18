# LinX

**English** · [中文](README.md)

A **LAN instant-messaging client** written in pure Python + PySide6, **speaking the IPMSG / IP Messenger / FeiQ protocol** — it talks to colleagues running those clients on the same network **directly**: messages, file transfer, group chats (**compatible with FeiQ group chat and group file sharing**), no server required.

> This project is an **independent AI implementation**: it does not use or contain any third-party client's source code, binaries, icons or artwork.
> The protocol implementation follows the public IPMSG specification plus interoperability testing.

---

## Features

- **Messages**: one-to-one text, emoticons, inline images, screenshots, window shake
- **Emoticons**: the 96 wire codes used by compatible clients are understood; they render as Unicode emoji locally (no third-party bitmap assets are distributed)
- **Files**: send and receive files / folders (resume, rate limiting, auto-accept rules)
- **Groups**: create, invite, group messages, group file sharing, leave — **compatible with FeiQ group chat and FeiQ group file sharing**
- **Sharing**: expose a directory of yours for others on the subnet to browse and download
- **Contacts**: automatic discovery (broadcast/multicast); other-subnet friend IP settings (IP ranges / specific IP list, optional batching with interval on refresh), grouping, aliases, personal signature, away states
- **Interface**: multiple skins, fonts, tray residency, auto-hide docked to the top edge, global screenshot hotkey
- **Platforms**: Windows 10/11, Linux (x86-64 / ARM64)

## Download

Each Release carries three artifacts:

| Platform | File | Notes |
|---|---|---|
| Windows | `LinX.exe` (directory build; unzip together with `_internal/`) | Portable, run in place |
| Linux x86-64 | `LinX-linux.tar.gz` | Unpack and run `./LinX`; requires glibc ≥ 2.39 (Ubuntu 24.04 or newer) |
| Linux ARM64 | `LinX-linux-arm64.tar.gz` | aarch64, same requirement; built by CI on an arm64 runner |

Data (history, settings, logs, received files) is written **next to the program** by default, so the whole folder can be copied away.

## Running from source

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
python main.py
```

Requires Python **3.12+**. In mainland China a mirror helps:
`-i https://pypi.tuna.tsinghua.edu.cn/simple`

## Packaging

```bash
python packaging/build.py --out dist --windowed     # directory build
python packaging/build.py --onefile                 # single file (slow cold start, not recommended)

# ARM64 must be built on an aarch64 machine (PyInstaller cannot cross-compile).
# Pushing a v* tag makes CI build it and attach it to the Release; you can also
# trigger ci.yml manually and pass release_tag.
```

A new package ships only a default `settings.json` with Chinese selected; it does **not** carry over data from a previous install.
Back up / restore history, groups and settings yourself.

## Tests

Everything uses the standard-library `unittest`, roughly 1400 cases:

```bash
python -m unittest tests.test_protocol tests.test_groups_share tests.test_engine
```

> 14 modules need **locally captured traffic samples** (`_ref/`) that are not part of the repository
> (they contain real network payloads). When absent those modules skip themselves and the rest still runs.
> See [docs/samples.md](docs/samples.md).
>
> Protocol details: [docs/protocol-notes.md](docs/protocol-notes.md).

## Networking notes

- Listens on **UDP 2425** by default (same as the compatible clients); file transfer uses TCP 2425
- If antivirus or the firewall prompts on first run, allow **private networks**, otherwise you can only message yourself
- On machines with many interfaces (Hyper-V / WSL / virtual adapters) pin one adapter under
  Settings → Network → Bind address, so packets do not leave through the wrong NIC

## License

- Project code: **MIT**, see [LICENSE](LICENSE)
- PySide6 / Qt dependency: **LGPLv3**. When redistributing binaries, include the license texts and
  instructions for obtaining the corresponding Qt sources; the shared libraries under
  `_internal/PySide6/Qt/lib` are replaceable.
