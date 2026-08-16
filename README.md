# Bluetooth Control Panel

A self-hosted web UI to remotely control a Bluetooth A2DP speaker connected to your homelab server.

## Stack
- **Backend**: FastAPI + bluetoothctl + pactl + ffmpeg
- **Frontend**: Vanilla HTML/CSS/JS (dark mode glassmorphism)
- **Runtime**: Docker → Kubernetes (k3s) via Argo CD

## Deployment
This app is deployed via the [homelab](https://github.com/DanielCraciunGitHub/homelab) GitOps repo.

The Docker image is built and pushed to `ghcr.io/danielcracuingithub/bluetooth-panel` on every push to `main`.
