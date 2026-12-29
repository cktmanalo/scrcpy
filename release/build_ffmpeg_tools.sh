#!/usr/bin/env bash
set -ex

if [[ $# != 1 ]]
then
    echo "Syntax: $0 <output directory>" >&2
    exit 1
fi

mkdir -p "$1"
OUTPUT="$(cd "$1" && pwd)"
SYSTEM="$(uname -s)"
unset CFLAGS CXXFLAGS LDFLAGS PKG_CONFIG_PATH

. "$(dirname "${BASH_SOURCE[0]}")/../app/deps/_init"

X264_COMMIT=b35605ace3ddf7c1a5d67a2eb553f034aef41d55
FFMPEG_VERSION=9.1
FFMPEG_SHA256SUM=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433

PREFIX="$INSTALL_DIR/ffmpeg-tools"
X264_DIR="$SOURCES_DIR/x264-$X264_COMMIT"
FFMPEG_DIR="$SOURCES_DIR/ffmpeg-$FFMPEG_VERSION"

if [[ ! -f "$X264_DIR/configure" ]]
then
    rm -rf "$X264_DIR"
    git init -q "$X264_DIR"
    for attempt in 1 2 3 4 5
    do
        git -C "$X264_DIR" fetch -q --depth 1 https://code.videolan.org/videolan/x264.git "$X264_COMMIT" && break
        sleep 15
    done
    git -C "$X264_DIR" checkout -q "$X264_COMMIT"
fi

if [[ ! -d "$FFMPEG_DIR" ]]
then
    cd "$SOURCES_DIR"
    get_file "https://ffmpeg.org/releases/ffmpeg-$FFMPEG_VERSION.tar.xz" "ffmpeg-$FFMPEG_VERSION.tar.xz" "$FFMPEG_SHA256SUM"
    tar xf "ffmpeg-$FFMPEG_VERSION.tar.xz"
fi

rm -rf "$PREFIX" "$BUILD_DIR/x264-tools" "$BUILD_DIR/ffmpeg-tools"
mkdir -p "$BUILD_DIR/x264-tools" "$BUILD_DIR/ffmpeg-tools"

if [[ "$SYSTEM" == Darwin ]]
then
    export MACOSX_DEPLOYMENT_TARGET=11.0
    SCREEN_OPTIONS=(--enable-avfoundation)
    PKG_CONFIG_PATHS="$PREFIX/lib/pkgconfig"
else
    STATIC_LIBS="$BUILD_DIR/ffmpeg-tools/static"
    mkdir -p "$STATIC_LIBS"
    for library in xcb xcb-render xcb-shm xcb-shape xcb-xfixes Xau Xdmcp bsd md z
    do
        ln -s "$(gcc -print-file-name="lib$library.a")" "$STATIC_LIBS/"
        test -f "$STATIC_LIBS/lib$library.a"
    done
    SCREEN_OPTIONS=(--enable-libxcb --enable-libxcb-shm --enable-libxcb-shape --enable-libxcb-xfixes
                    --extra-ldflags="-L$STATIC_LIBS" --extra-libs="-lxcb-render -lxcb -lXau -lXdmcp -lbsd -lmd")
    PKG_CONFIG_PATHS="$PREFIX/lib/pkgconfig:$(pkg-config --variable pc_path pkg-config)"
fi

cd "$BUILD_DIR/x264-tools"
"$X264_DIR/configure" --prefix="$PREFIX" --enable-static --enable-pic --disable-cli --disable-opencl
make -j"$NPROC"
make install

export PKG_CONFIG_LIBDIR="$PKG_CONFIG_PATHS"
cd "$BUILD_DIR/ffmpeg-tools"
"$FFMPEG_DIR/configure" \
    --prefix="$PREFIX" \
    --pkg-config-flags=--static \
    --disable-autodetect \
    --disable-debug \
    --disable-doc \
    --disable-ffplay \
    --disable-network \
    "${SCREEN_OPTIONS[@]}" \
    --enable-gpl \
    --enable-libx264 \
    --enable-zlib
make -j"$NPROC"
make install

for tool in ffmpeg ffprobe
do
    if [[ "$SYSTEM" == Darwin ]]
    then
        libraries="$(otool -L "$PREFIX/bin/$tool" | tail -n +2)"
        system='^[[:space:]]+(/usr/lib/|/System/Library/)'
    else
        libraries="$(readelf -d "$PREFIX/bin/$tool" | grep NEEDED)"
        system='\[(ld-linux-x86-64|lib(c|m|mvec|dl|rt|pthread))\.so\.[0-9]+\]'
    fi
    if grep -vE "$system" <<< "$libraries"
    then
        echo "$tool needs libraries that are not part of the system" >&2
        exit 1
    fi
    cp "$PREFIX/bin/$tool" "$OUTPUT/"
done
cp "$FFMPEG_DIR/COPYING.GPLv2" "$OUTPUT/ffmpeg-LICENSE.txt"

"$OUTPUT/ffprobe" -version
"$OUTPUT/ffmpeg" -hide_banner -encoders > "$BUILD_DIR/ffmpeg-tools/encoders.txt"
grep libx264 "$BUILD_DIR/ffmpeg-tools/encoders.txt"
