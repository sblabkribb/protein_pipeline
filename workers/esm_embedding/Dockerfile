# 2.14 is the last PyTorch release with CUDA 12 builds. The CUDA 13 images need
# NVIDIA driver 580 or newer on the host.
FROM pytorch/pytorch:2.14.1-cuda12.6-cudnn9-runtime

ENV PYTHONUNBUFFERED=1 \
    HF_HOME=/workspace/hf_cache \
    HF_HUB_CACHE=/workspace/hf_cache \
    ESM_MODEL_NAME=facebook/esm2_t6_8M_UR50D \
    ESM_BATCH_SIZE=64 \
    ESM_MAX_LENGTH=1024

WORKDIR /app

COPY requirements.txt /app/requirements.txt
# This base image uses Ubuntu's own Python, where pip refuses to install without
# the flag.
RUN pip install --no-cache-dir --break-system-packages -r /app/requirements.txt

COPY embedder.py handler.py http_server.py /app/

CMD ["python", "-u", "/app/handler.py"]
