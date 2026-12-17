FROM debian:trixie AS builder

ENV P8_PLATFORM_VERSION=2.1.0.1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get -y update \
    && apt-get -y install --no-install-recommends \
        build-essential cmake git ca-certificates curl \
        libudev-dev swig python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Raspberry Pi userland (legacy firmware CEC API used by libcec's RPi adapter).
# Built directly instead of ./buildme, which picks a cross toolchain when
# uname is not armv7l. GCC 14 turns some old C idioms in it into errors.
RUN curl -L https://api.github.com/repos/raspberrypi/userland/tarball | tar xz \
    && cd raspberrypi-userland* \
    && mkdir build && cd build \
    && cmake -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
        -DCMAKE_C_FLAGS="-Wno-error=implicit-function-declaration -Wno-error=incompatible-pointer-types -Wno-error=int-conversion" \
        .. \
    && make -j4 \
    && make install \
    && cd / && rm -rf raspberrypi-userland*

# P8 platform
ADD https://github.com/Pulse-Eight/platform/archive/p8-platform-${P8_PLATFORM_VERSION}.tar.gz /root/
RUN cd /root \
    && tar xzf p8-platform-${P8_PLATFORM_VERSION}.tar.gz && rm p8-platform-*.tar.gz && mv platform* platform \
    && mkdir platform/build \
    && cd platform/build \
    && cmake -DCMAKE_INSTALL_PREFIX:PATH=/usr -DCMAKE_POLICY_VERSION_MINIMUM=3.5 .. \
    && make \
    && make install

# To allow partial caching during rebuild
ENV LIBCEC_BUILD=13

# HDMI-ARC specific support library
RUN cd /root \
    && git clone -b hdmi-arc https://github.com/iasmanis/libcec.git \
    && cd libcec \
    && git log --pretty=format:'%h : %s' --graph > /root/LIBCEC-CHANGELOG \
    && mkdir build \
    && cd build \
    && cmake -DCMAKE_INSTALL_PREFIX:PATH=/usr \
        -DRPI_INCLUDE_DIR=/opt/vc/include \
        -DRPI_LIB_DIR=/opt/vc/lib \
        -DPYTHON_LIBRARY="$(python3 -c 'import sysconfig; print(sysconfig.get_config_var("LIBDIR") + "/" + sysconfig.get_config_var("LDLIBRARY"))')" \
        -DPYTHON_INCLUDE_DIR="$(python3 -c 'import sysconfig; print(sysconfig.get_path("include"))')" \
        .. \
    && make -j4 \
    && make install DESTDIR=/opt/libcec \
    # Debian's python3 looks in /usr/lib/python3/dist-packages, not the
    # versioned dir libcec installs to
    && mkdir -p /opt/libcec/usr/lib/python3/dist-packages \
    && mv /opt/libcec/usr/lib/python3.*/dist-packages/* /opt/libcec/usr/lib/python3/dist-packages/ \
    && rm -rf /opt/libcec/usr/lib/python3.* /root/libcec


FROM debian:trixie-slim

RUN apt-get -y update \
    && apt-get -y install --no-install-recommends \
        python3 libpython3.13 python3-paho-mqtt libudev1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/vc/lib /usr/lib/arm-linux-gnueabihf/
COPY --from=builder /opt/libcec /
COPY --from=builder /root/LIBCEC-CHANGELOG /root/LIBCEC-CHANGELOG

RUN ldconfig && python3 -c 'import cec; print("libcec python module OK")'

WORKDIR /app

COPY ./assets /app

CMD ["python3", "-u", "bridge.py" ]
