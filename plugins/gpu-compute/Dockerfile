FROM pytorch/pytorch:2.6.0-cuda12.6-cudnn9-runtime

ARG APT_MIRROR=archive.ubuntu.com
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV DEBIAN_FRONTEND=noninteractive

# Install Mesa D3D12 (hardware-accelerated OpenGL/EGL/WebGL2 over WSL2 /dev/dxg),
# Xvfb (virtual display for headed GUI/WebGL apps inside offline containers),
# ffmpeg, and Chromium runtime dependencies.
RUN if [ "$APT_MIRROR" != "archive.ubuntu.com" ]; then \
        sed -i "s|archive.ubuntu.com|${APT_MIRROR}|g; s|security.ubuntu.com|${APT_MIRROR}|g" /etc/apt/sources.list; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
        libgl1-mesa-dri \
        libglx-mesa0 \
        libegl-mesa0 \
        libgl1 \
        libegl1 \
        libgles2 \
        mesa-utils \
        xvfb \
        xauth \
        ffmpeg \
        fonts-dejavu-core \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install pytest and Playwright + Chromium browser for offline WebGL2 rendering & verification.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" \
        pytest==8.3.5 \
        playwright==1.51.0 \
        pillow==11.1.0 \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Bake container-side read-only helper scripts directly into the image so the host
# plugin directory is never bind-mounted into containers or exposed in /proc/self/mountinfo.
COPY sandbox_site /opt/gpu-sandbox

# Ensure WSL2 D3D12 libs mounted read-only at /usr/lib/wsl/lib are discoverable by Mesa.
RUN echo "/usr/lib/wsl/lib" > /etc/ld.so.conf.d/wsl-gpu.conf \
    && chmod -R a+rX /opt/ms-playwright /opt/gpu-sandbox

WORKDIR /workspace
