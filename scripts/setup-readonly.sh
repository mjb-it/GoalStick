#!/bin/bash
#
# GoalStick Read-Only Filesystem Setup
#
# This script configures the Raspberry Pi with an overlay filesystem
# to protect the SD card from corruption due to power loss.
#
# With the overlay active, everything written under / goes to RAM and is gone
# after a reboot. The few things that must survive (GoalStick config, WiFi
# profiles, Bluetooth adapter state) live in a small ext4 filesystem kept in
# an image file on the boot partition, which the overlay does not cover. It
# is mounted at /persistent and bind-mounted over the directories below.
# Logs go to tmpfs and are lost on reboot.
#
# Run this AFTER make deploy, with the overlay NOT active, then reboot.
#
# Version 1 of this script created /persistent as a plain directory on the
# root filesystem. The overlay covers that too, so a team or WiFi network
# chosen in the app was forgotten at the next reboot. Running this version
# on such a device (overlay off: sudo goalstick-rw, reboot) upgrades it.
#

set -euo pipefail

SETUP_VERSION=2
PERSISTENT_DIR="/persistent"
IMAGE_NAME="goalstick-persistent.img"
IMAGE_SIZE_MB=64
MARKER_NAME=".overlay-configured"
OVERLAY_CONFIGURED="/etc/goalstick/$MARKER_NAME"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    log_error "Please run as root (sudo)"
    exit 1
fi

# Everything below writes to the root filesystem. With the overlay active
# those writes land in RAM and vanish at the next boot.
if grep -q "overlayroot" /proc/mounts; then
    log_error "The read-only overlay is active, so nothing this script does would survive a reboot."
    log_error "Run 'sudo goalstick-rw', reboot, and run this script again."
    exit 1
fi

# Check if already configured (an empty marker was written by version 1)
if [ -f "$OVERLAY_CONFIGURED" ]; then
    INSTALLED_VERSION="$(tr -cd '0-9' < "$OVERLAY_CONFIGURED" || true)"
    INSTALLED_VERSION="${INSTALLED_VERSION:-1}"
    if [ "$INSTALLED_VERSION" -ge "$SETUP_VERSION" ]; then
        log_info "Overlay filesystem already configured (version $INSTALLED_VERSION). Skipping."
        exit 0
    fi
    log_warn "Upgrading read-only setup from version $INSTALLED_VERSION to $SETUP_VERSION"
    log_warn "(the earlier setup did not really keep settings across reboots)"
fi

log_info "Setting up read-only filesystem for GoalStick..."

# =============================================================================
# Step 1: Install required packages
# =============================================================================
log_info "Step 1: Installing required packages..."

if ! dpkg -l | grep -q "^ii  overlayroot"; then
    apt-get update
    apt-get install -y overlayroot
    log_info "overlayroot installed"
else
    log_info "overlayroot already installed"
fi

# =============================================================================
# Step 2: Create the persistent storage image
# =============================================================================
log_info "Step 2: Setting up persistent storage..."

if mountpoint -q /boot/firmware; then
    BOOT_DIR="/boot/firmware"
elif mountpoint -q /boot; then
    BOOT_DIR="/boot"
else
    log_error "No separate boot partition is mounted at /boot/firmware or /boot."
    log_error "Persistent storage needs somewhere the overlay does not cover."
    exit 1
fi
IMAGE="$BOOT_DIR/$IMAGE_NAME"

if [ -f "$IMAGE" ]; then
    log_info "Using existing $IMAGE"
else
    FREE_MB="$(df --output=avail -m "$BOOT_DIR" | tail -n 1 | tr -d ' ')"
    if [ "$FREE_MB" -lt $((IMAGE_SIZE_MB + 32)) ]; then
        log_error "Only ${FREE_MB} MB free on $BOOT_DIR; need $((IMAGE_SIZE_MB + 32)) MB."
        exit 1
    fi
    # Written under a temporary name so an interrupted run does not leave a
    # half-made image that the next run would take for a good one.
    rm -f "$IMAGE.tmp"
    dd if=/dev/zero of="$IMAGE.tmp" bs=1M count="$IMAGE_SIZE_MB" conv=fsync status=none
    mkfs.ext4 -q -F -m 0 -L gs-persist "$IMAGE.tmp"
    mv "$IMAGE.tmp" "$IMAGE"
    sync
    log_info "Created $IMAGE (${IMAGE_SIZE_MB} MB, ext4)"
fi

# =============================================================================
# Step 3: Copy existing config into persistent storage
# =============================================================================
log_info "Step 3: Copying config to persistent storage..."

STAGE="$(mktemp -d /run/goalstick-persist.XXXXXX)"
cleanup() {
    if mountpoint -q "$STAGE"; then
        umount "$STAGE" || true
    fi
    rmdir "$STAGE" 2>/dev/null || true
}
trap cleanup EXIT
mount -o loop "$IMAGE" "$STAGE"

# seed <live directory> <directory inside the image>
# Copies what is there now, with owners and modes (NetworkManager ignores
# profiles that are not 0600 root). Never overwrites: if the image already
# holds something for this directory it is newer than nothing.
seed() {
    local src="$1" dst="$STAGE/$2"
    mkdir -p "$dst"
    if [ -d "$src" ]; then
        chown --reference="$src" "$dst"
        chmod --reference="$src" "$dst"
        if [ -z "$(ls -A "$dst")" ]; then
            cp -a "$src/." "$dst/"
            log_info "Copied $src"
        else
            log_info "Kept existing copy of $src"
        fi
    fi
}

mkdir -p /etc/goalstick
seed /etc/goalstick goalstick
seed /var/lib/bluetooth bluetooth/lib
# The whole directory, not only wpa_supplicant.conf: it also holds the
# scripts the wpasupplicant package installs, which a bind mount would hide.
seed /etc/wpa_supplicant wpa_supplicant
seed /etc/NetworkManager/system-connections NetworkManager

echo "$SETUP_VERSION" > "$STAGE/goalstick/$MARKER_NAME"
sync
umount "$STAGE"

mkdir -p "$PERSISTENT_DIR"

# =============================================================================
# Step 4: Create mount units for persistent data
# =============================================================================
log_info "Step 4: Creating systemd mount units..."

# None of these are required by local-fs.target (only wanted): if the image
# is ever unreadable the Pi still boots, on the settings baked into the root
# filesystem, instead of stopping in emergency mode.
cat > /etc/systemd/system/persistent.mount << EOF
[Unit]
Description=GoalStick persistent storage
DefaultDependencies=no
RequiresMountsFor=$BOOT_DIR
Before=local-fs.target umount.target
Conflicts=umount.target

[Mount]
What=$IMAGE
Where=$PERSISTENT_DIR
Type=ext4
Options=loop,noatime

[Install]
WantedBy=local-fs.target
EOF

MOUNT_UNITS=("persistent.mount")

# bind_unit <directory in /persistent> <where> <description> [start before]
bind_unit() {
    local what="$PERSISTENT_DIR/$1" where="$2" description="$3" before="${4:-}"
    local unit
    # systemd requires the unit name to be the escaped mount path
    unit="$(systemd-escape --path --suffix=mount "$where")"
    cat > "/etc/systemd/system/$unit" << EOF
[Unit]
Description=$description
DefaultDependencies=no
Requires=persistent.mount
After=persistent.mount
Before=local-fs.target umount.target $before
Conflicts=umount.target

[Mount]
What=$what
Where=$where
Type=none
Options=bind

[Install]
WantedBy=local-fs.target
EOF
    MOUNT_UNITS+=("$unit")
}

bind_unit goalstick /etc/goalstick "Bind mount for GoalStick config" goalstick.service
bind_unit bluetooth/lib /var/lib/bluetooth "Bind mount for Bluetooth state" bluetooth.service
if [ -d /etc/wpa_supplicant ]; then
    bind_unit wpa_supplicant /etc/wpa_supplicant "Bind mount for WiFi config (wpa_supplicant)" wpa_supplicant.service
fi
if [ -d /etc/NetworkManager/system-connections ]; then
    bind_unit NetworkManager /etc/NetworkManager/system-connections \
        "Bind mount for WiFi profiles (NetworkManager)" NetworkManager.service
fi

# Enable the mount units
systemctl daemon-reload
for unit in "${MOUNT_UNITS[@]}"; do
    systemctl enable "$unit"
done

log_info "Mount units created and enabled"

# =============================================================================
# Step 5: Configure tmpfs for logs
# =============================================================================
log_info "Step 5: Configuring tmpfs for logs..."

# Add tmpfs entry for /var/log/goalstick if not already present
if ! grep -q "/var/log/goalstick" /etc/fstab; then
    echo "tmpfs /var/log/goalstick tmpfs defaults,noatime,nosuid,nodev,noexec,mode=0755,size=10M 0 0" >> /etc/fstab
    log_info "Added tmpfs mount for GoalStick logs"
else
    log_info "tmpfs for logs already configured"
fi

# =============================================================================
# Step 6: Configure overlayroot
# =============================================================================
log_info "Step 6: Configuring overlay filesystem..."

# Backup original config
if [ -f /etc/overlayroot.conf ] && [ ! -f /etc/overlayroot.conf.bak ]; then
    cp /etc/overlayroot.conf /etc/overlayroot.conf.bak
fi

# Configure overlayroot to use tmpfs overlay
cat > /etc/overlayroot.conf << 'EOF'
# GoalStick overlay configuration
# Root filesystem is read-only with tmpfs overlay
# Changes are lost on reboot (except for bind-mounted persistent dirs)
overlayroot="tmpfs:swap=1,recurse=0"
EOF

log_info "Overlay filesystem configured"

# =============================================================================
# Step 7: Create helper scripts
# =============================================================================
log_info "Step 7: Creating helper scripts..."

# Script to disable the overlay for manual changes
cat > /usr/local/bin/goalstick-rw << 'EOF'
#!/bin/bash
# Turn the read-only overlay off from the next boot, for manual changes.
# Usage: sudo goalstick-rw, then reboot.
#
# When done: sudo goalstick-ro, then reboot.

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root (sudo)"
    exit 1
fi

if grep -q "overlayroot" /proc/mounts; then
    # /etc/overlayroot.conf as seen from here is a copy in RAM. The real one
    # is on the filesystem underneath, reached through overlayroot-chroot.
    if ! command -v overlayroot-chroot > /dev/null; then
        echo "overlayroot-chroot not found - cannot change the real root filesystem"
        exit 1
    fi
    if overlayroot-chroot sh -c 'echo "overlayroot=\"\"" > /etc/overlayroot.conf'; then
        echo "Overlay will be OFF after the next boot."
        echo "1. sudo reboot"
        echo "2. Make your changes"
        echo "3. sudo goalstick-ro"
        echo "4. sudo reboot"
    else
        echo "Could not disable the overlay."
        exit 1
    fi
else
    echo "System is already in read-write mode."
fi
EOF
chmod +x /usr/local/bin/goalstick-rw

# Script to re-enable overlay
cat > /usr/local/bin/goalstick-ro << 'EOF'
#!/bin/bash
# Re-enable read-only overlay
# Usage: goalstick-ro

if [ "$EUID" -ne 0 ]; then
    echo "Please run as root (sudo)"
    exit 1
fi

if grep -q "overlayroot" /proc/mounts; then
    echo "Overlay is already active."
    exit 0
fi

cat > /etc/overlayroot.conf << 'CONF'
overlayroot="tmpfs:swap=1,recurse=0"
CONF

echo "Overlay re-enabled. Reboot to activate read-only mode."
EOF
chmod +x /usr/local/bin/goalstick-ro

# Script to check overlay status
cat > /usr/local/bin/goalstick-status << 'EOF'
#!/bin/bash
# Check if overlay is active

if grep -q "overlayroot" /proc/mounts; then
    echo "Overlay: ACTIVE (read-only root)"
else
    echo "Overlay: INACTIVE (read-write root)"
fi

echo ""
if mountpoint -q /persistent; then
    echo "Persistent storage: mounted"
else
    echo "Persistent storage: NOT MOUNTED - settings will not survive a reboot while the overlay is active"
fi

echo ""
echo "Persistent mounts:"
mount | grep "/persistent" || echo "  (none active)"
EOF
chmod +x /usr/local/bin/goalstick-status

log_info "Helper scripts created: goalstick-rw, goalstick-ro, goalstick-status"

# =============================================================================
# Step 8: Mark as configured
# =============================================================================
# Here for the rest of this boot; the copy written into the image in step 3
# is the one seen once /etc/goalstick is bind-mounted from it.
echo "$SETUP_VERSION" > "$OVERLAY_CONFIGURED"

log_info ""
log_info "============================================"
log_info "Read-only filesystem setup complete!"
log_info "============================================"
log_info ""
log_info "Persistent storage: $IMAGE, mounted at $PERSISTENT_DIR"
log_info "  - GoalStick config:  $PERSISTENT_DIR/goalstick/"
log_info "  - Bluetooth state:   $PERSISTENT_DIR/bluetooth/"
log_info "  - WiFi profiles:     $PERSISTENT_DIR/NetworkManager/ and $PERSISTENT_DIR/wpa_supplicant/"
log_info ""
log_info "Helper commands:"
log_info "  - goalstick-status  Check overlay and persistent storage"
log_info "  - goalstick-rw      Disable overlay from the next boot"
log_info "  - goalstick-ro      Re-enable overlay"
log_info ""
log_warn "REBOOT REQUIRED to activate read-only mode!"
log_info "After the reboot, 'goalstick-status' should report: Persistent storage: mounted"
log_info ""
