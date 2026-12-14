#!/bin/sh
# Build a ready-to-flash BorkedSight image from the official Raspberry Pi OS Lite (64-bit)
# image: INDI and drivers built from source, ASTAP and the D05 star database, BorkedSight
# in /opt/borkedsight running as the system user _borkedsight, everything from
# deploy/pi/setup-pi.sh (GPS, status screen, hotspot), and the web page's planetarium.
#
# Runs as root on 64-bit ARM Linux (GitHub's ubuntu-24.04-arm runners), from a git
# checkout. On an x86 machine it would need qemu-user-static and take many hours.
#
#   sudo sh deploy/image/build-image.sh [OUTPUT_NAME]
#
# BASE_URL=... picks another Raspberry Pi OS image (an .img.xz with a .sha256 next to it).
# INDI_VERSION and INDI_DRIVERS are passed to deploy/pi/build-indi.sh.
# INDI_CACHE=file.tar.gz reuses (or saves) the INDI build; see build-indi.sh.
# PLANETARIUM_TARBALL=planetarium.tar.gz (from the Planetarium workflow or
# tools/install-planetarium.sh) puts the planetarium in the image, without the sky photos
# (they're the survey's, not ours to pass on). Without it the image has no planetarium.
set -eu
REPO=$(cd "$(dirname "$0")/../.." && pwd)
OUT=${1:-borkedsight-pi-arm64}
BASE_URL=${BASE_URL:-https://downloads.raspberrypi.com/raspios_lite_arm64_latest}
GROW_MB=${GROW_MB:-1536}            # room for what gets installed (INDI builds outside the image)
SVC_USER=_borkedsight
SVC_HOME=/var/lib/borkedsight
SVC_DATA=$SVC_HOME/.local/share/borkedsight     # BorkedSight's default data_dir for that user
PLANETARIUM_TARBALL=${PLANETARIUM_TARBALL:-}
OUTDIR=$(pwd)
WORK=$OUTDIR/image-work
MNT=$WORK/root

say() { printf '\n==== %s\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
[ "$(uname -m)" = aarch64 ] || { echo "needs a 64-bit ARM machine (got $(uname -m))" >&2; exit 1; }
if [ -n "$PLANETARIUM_TARBALL" ]; then
    [ -s "$PLANETARIUM_TARBALL" ] || { echo "PLANETARIUM_TARBALL: no such file: $PLANETARIUM_TARBALL" >&2; exit 1; }
    PLANETARIUM_TARBALL=$(cd "$(dirname "$PLANETARIUM_TARBALL")" && pwd)/$(basename "$PLANETARIUM_TARBALL")
fi

LOOP=
cleanup() {
    set +e
    for m in root/src boot/firmware dev/pts dev proc sys run; do umount "$MNT/$m" 2>/dev/null; done
    umount "$MNT" 2>/dev/null
    [ -z "$LOOP" ] || losetup -d "$LOOP"
}
trap cleanup EXIT

mkdir -p "$WORK"
cd "$WORK"

say "Base image"
url=$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$BASE_URL")
base=$(basename "$url")
echo "$url"
curl -fsSL --retry 3 -o "$base" "$url"
curl -fsSL --retry 3 -o "$base.sha256" "$url.sha256"
sha256sum -c "$base.sha256"
xz -d -T0 "$base"
IMG=${base%.xz}
echo "${base%.img.xz}" > base-image.txt

say "Grow the root partition by $GROW_MB MB"
truncate -s +"${GROW_MB}M" "$IMG"
# parted makes up a new MBR disk ID when the boot code is empty, which would break the
# root=PARTUUID= the image boots with (Raspberry Pi OS's own resize script guards
# against the same). Put the original back if it changed.
dd if="$IMG" of=mbr.orig bs=512 count=1 2>/dev/null
parted -s "$IMG" resizepart 2 100%
if ! dd if="$IMG" bs=512 count=1 2>/dev/null | cmp -s -n 4 -i 440:440 - mbr.orig; then
    echo "parted changed the disk ID; restoring it"
    dd if=mbr.orig of="$IMG" bs=1 skip=440 seek=440 count=4 conv=notrunc 2>/dev/null
fi
LOOP=$(losetup -fP --show "$IMG")
e2fsck -pf "${LOOP}p2" || [ $? -le 1 ]      # 1: errors fixed
resize2fs "${LOOP}p2"

say "Mount"
mkdir -p "$MNT"
mount "${LOOP}p2" "$MNT"
mount "${LOOP}p1" "$MNT/boot/firmware"
mount --bind /dev "$MNT/dev"
mount --bind /dev/pts "$MNT/dev/pts"
mount -t proc proc "$MNT/proc"
mount -t sysfs sys "$MNT/sys"
mount -t tmpfs tmpfs "$MNT/run"       # empty /run: setup-pi.sh sees no running systemd
# Sources and build trees (several GB) go on the build machine's disk, not into the image.
mkdir -p "$WORK/src" "$MNT/root/src"
mount --bind "$WORK/src" "$MNT/root/src"
# DNS for apt inside the image; the image's own resolv.conf (maybe a symlink) goes back after.
mkdir -p saved
if [ -e "$MNT/etc/resolv.conf" ] || [ -L "$MNT/etc/resolv.conf" ]; then mv "$MNT/etc/resolv.conf" saved/; fi
if [ -s /run/systemd/resolve/resolv.conf ]; then
    cp /run/systemd/resolve/resolv.conf "$MNT/etc/resolv.conf"
else
    cp -L /etc/resolv.conf "$MNT/etc/resolv.conf"
fi
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"      # don't start services
chmod 755 "$MNT/usr/sbin/policy-rc.d"
# First boot makes these per box; keep them exactly as Raspberry Pi OS ships them.
cp -P "$MNT/etc/machine-id" saved/ 2>/dev/null || :
ls "$MNT"/etc/ssh/ssh_host_* > saved/host-keys 2>/dev/null || :

say "BorkedSight into /opt/borkedsight"
rm -rf "$MNT/opt/borkedsight"
mkdir -p "$MNT/opt/borkedsight"
# safe.directory: we're root, the checkout belongs to the CI user
git -c safe.directory="$REPO" -C "$REPO" archive --format=tar HEAD | tar -x -C "$MNT/opt/borkedsight"
git -c safe.directory="$REPO" -C "$REPO" describe --tags --always > "$MNT/opt/borkedsight/VERSION" || :

say "Inside the image"
if [ -n "${INDI_CACHE:-}" ] && [ -s "$INDI_CACHE" ]; then cp "$INDI_CACHE" "$WORK/src/indi.tar.gz"; fi
if [ -n "$PLANETARIUM_TARBALL" ]; then cp "$PLANETARIUM_TARBALL" "$WORK/src/planetarium.tar.gz"; fi
cat > "$MNT/tmp/provision.sh" <<EOF
#!/bin/sh
set -eu
export HOME=/root DEBIAN_FRONTEND=noninteractive
id $SVC_USER >/dev/null 2>&1 || useradd --system --create-home --home-dir $SVC_HOME \
    --shell /usr/sbin/nologin --comment "BorkedSight service" $SVC_USER
cd /opt/borkedsight
apt-get update -qq
apt-get install -y -q --no-install-recommends curl unzip ca-certificates
REPLACE_DEBIAN_INDI=1 ${INDI_CACHE:+INDI_CACHE=/root/src/indi.tar.gz} sh deploy/pi/build-indi.sh
SKIP_SVBONY=1 sh deploy/pi/install-thirdparty.sh
BS_USER=$SVC_USER sh deploy/pi/setup-pi.sh
if [ -s /root/src/planetarium.tar.gz ]; then
    # Where BorkedSight looks by default, owned by the user it runs as.
    install -d -o $SVC_USER -g $SVC_USER $SVC_HOME/.local $SVC_HOME/.local/share $SVC_DATA
    TARBALL=/root/src/planetarium.tar.gz DSS_ORDER=0 sh tools/install-planetarium.sh $SVC_DATA/planetarium
    chown -R $SVC_USER: $SVC_DATA/planetarium
else
    echo "No PLANETARIUM_TARBALL: the image has no planetarium"
fi
apt-get clean
EOF
chroot "$MNT" /bin/sh /tmp/provision.sh
if [ -n "${INDI_CACHE:-}" ] && [ -s "$WORK/src/indi.tar.gz" ]; then
    mkdir -p "$(dirname "$INDI_CACHE")"
    mv "$WORK/src/indi.tar.gz" "$INDI_CACHE"
fi
umount "$MNT/root/src"
rmdir "$MNT/root/src"
rm -rf "$WORK/src"
df -h "$MNT" | tail -1 | awk '{print "Image root filesystem: " $3 " used, " $4 " free"}'

say "Tidy up"
rm -f "$MNT/tmp/provision.sh" "$MNT/usr/sbin/policy-rc.d"
rm -rf "$MNT/var/lib/apt/lists/"* "$MNT/var/cache/apt/"*.bin "$MNT/root/.cache"
for k in "$MNT"/etc/ssh/ssh_host_*; do       # keys made during the build: not shared by every box
    [ -e "$k" ] || continue
    grep -qxF "$k" saved/host-keys || rm -f "$k"
done
if [ -e saved/machine-id ] || [ -L saved/machine-id ]; then cp -P saved/machine-id "$MNT/etc/machine-id"; fi
rm -f "$MNT/etc/resolv.conf"
if [ -e saved/resolv.conf ] || [ -L saved/resolv.conf ]; then mv saved/resolv.conf "$MNT/etc/"; fi
fstrim "$MNT"                             # zero the free space so it compresses away
cleanup
LOOP=
trap - EXIT

say "Compress"
xz -T0 -6 -c "$IMG" > "$OUTDIR/$OUT.img.xz"
cd "$OUTDIR"
sha256sum "$OUT.img.xz" > "$OUT.img.xz.sha256"
cp "$WORK/base-image.txt" "$OUT.base-image.txt"
rm -rf "$WORK"
ls -l "$OUT".*
