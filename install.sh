#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="heater"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-$USER}"
TARGET_HOME="$(getent passwd "$TARGET_USER" | cut -d: -f6)"

if [[ "$TARGET_USER" == "root" ]]; then
    echo "Error: Run ./install.sh as your regular Pi user (not directly as root)."
    exit 1
fi

# # 1. Locate uv (check standard PATH and ~/.local/bin)
# UV_PATH="$(sudo -u "$TARGET_USER" bash -lc 'command -v uv || true')"
# if [[ -z "$UV_PATH" && -x "$TARGET_HOME/.local/bin/uv" ]]; then
#     UV_PATH="$TARGET_HOME/.local/bin/uv"
# fi

# if [[ -z "$UV_PATH" ]]; then
#     echo "Error: 'uv' not found for user $TARGET_USER."
#     echo "Install it first: curl -LsSf https://astral.sh | sh"
#     exit 1
# fi

echo "==> Installing $SERVICE_NAME for user '$TARGET_USER' in $REPO_DIR"

# # 2. Create/sync virtual environment as the target user
# sudo -u "$TARGET_USER" "$UV_PATH" sync --directory "$REPO_DIR"

# 3. Ensure user is in the bluetooth group (needed for D-Bus / BlueZ GATT server)
if getent group bluetooth >/dev/null; then
    sudo usermod -aG bluetooth "$TARGET_USER"
fi

# 4. Configure passwordless sudo for /usr/bin/date (used by BLE Time Sync)
SUDOERS_FILE="/etc/sudoers.d/${SERVICE_NAME}-time-sync"
echo "$TARGET_USER ALL=(ALL) NOPASSWD: /usr/bin/date, /usr/sbin/poweroff, /sbin/poweroff" | sudo tee "$SUDOERS_FILE" >/dev/null
sudo chmod 0440 "$SUDOERS_FILE"
sudo visudo -cf "$SUDOERS_FILE"

# 5. Render and install the systemd unit
    # -e "s|__UV_PATH__|${UV_PATH}|g" \
sed \
    -e "s|__USER__|${TARGET_USER}|g" \
    -e "s|__HOME__|${TARGET_HOME}|g" \
    -e "s|__WORKDIR__|${REPO_DIR}|g" \
    "$REPO_DIR/heater.service" | sudo tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null

# 6. Reload systemd, enable at boot, and start
sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE_NAME}.service"

echo "==> Done! Check status with: sudo systemctl status ${SERVICE_NAME}"
