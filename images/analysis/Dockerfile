FROM python:3.12-slim

ARG DEBIAN_MIRROR=https://deb.debian.org/debian
RUN sed -i "s#http://deb.debian.org/debian#${DEBIAN_MIRROR}#g" /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=1 update \
    && apt-get install -y --no-install-recommends fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /opt/analysis/
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir --only-binary=:all: -r /opt/analysis/requirements.txt \
    && pip check

# 运行时根文件系统只读，只有工作区适合写临时文件和字体缓存。
ENV TMPDIR=/workspace HOME=/workspace MPLCONFIGDIR=/workspace/.matplotlib \
    MPLBACKEND=Agg OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1
RUN printf '\nfont.family: WenQuanYi Zen Hei, DejaVu Sans\naxes.unicode_minus: False\n' \
    >> "$(python -c 'import matplotlib; print(matplotlib.get_data_path())')/matplotlibrc"
