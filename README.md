# Cockpit

A one-page live dashboard for the computer it runs on: CPU (per core, clock speed,
temperature), memory and swap, GPU, network, disk activity and space, and a process list
you can sort, filter and kill from. It also has an optional built-in terminal. Everything
updates once a second, and the server keeps the last two minutes so a page you just
opened already has graphs.

It's one Python file and two HTML pages, and the only thing to install is `psutil`.

(Not related to the Cockpit web console from cockpit-project.org.)

## Run

```sh
pip install psutil
python3 server.py                               # http://127.0.0.1:8787
python3 server.py --host 0.0.0.0 --port 8787    # reachable from other devices (read Security first)
```

Needs Python 3.9 or newer.

## What works where

|                                               | Linux                                  | macOS | Windows        |
|-----------------------------------------------|----------------------------------------|-------|----------------|
| CPU, memory, swap, network, disks, processes  | yes                                    | yes   | yes            |
| CPU temperature                               | Intel, AMD, Raspberry Pi and ARM boards | no    | no             |
| GPU                                           | NVIDIA (`nvidia-smi`), AMD (`amdgpu`)  | no    | NVIDIA (`nvidia-smi`) |
| Terminal                                      | yes                                    | yes   | no             |

- psutil can't read temperatures on macOS or Windows, so the Temps tile shows "–" there.
- Intel and Apple GPUs aren't read. When no GPU is found, the GPU card hides itself.
- Only the first GPU is shown. VRAM per process is NVIDIA only.
- Tested on Linux (Intel CPU + NVIDIA GPU, and AMD Ryzen + AMD integrated graphics) and on
  macOS 26 (Intel). Not yet tested on a real Windows machine.

## Security

- **The dashboard has no password.** Anyone who can reach the port sees everything on it,
  including the full command line of every process. The default `--host 127.0.0.1` keeps
  it on this computer. Only use `--host 0.0.0.0` on a network you trust.
- **The terminal is a login shell** running as whoever started the server. It's shared:
  all open dashboards type into one shell, and all open `/shell` pages into another.
  - On the computer itself (`http://localhost:8787`) it opens with **no password**, so don't
    run Cockpit on a computer other people log in to.
  - From another device it only works from the same local network or over Tailscale, and
    only after a password. Set one with `python3 server.py --set-password`. It's stored as
    an scrypt hash in `~/.config/cockpit/auth.json`, and setting it again logs everyone
    out. Five wrong passwords in a row lock logins for five minutes.
  - With no password set, other devices can't open the terminal at all.
- The kill button only works from the computer itself.
- The pages load xterm.js from cdn.jsdelivr.net, so the terminal needs internet access.

The dashboard's terminal panel only shows on localhost. From other devices, open `/shell`,
a full-screen terminal made for phones with an extra row of keys (Esc, Tab, Ctrl, Alt,
arrows, Home/End, PgUp/PgDn).

## Start at login (Linux, systemd)

`~/.config/systemd/user/cockpit.service`:

```ini
[Unit]
Description=Cockpit system dashboard
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 %h/cockpit/server.py --port 8787
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
```

```sh
systemctl --user enable --now cockpit
loginctl enable-linger "$USER"     # keep it running while you're logged out
```

## License

MIT
