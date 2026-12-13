# ==========================================
# STAGE 1: C++ Builder
# ==========================================
FROM python:3.10-slim AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    cmake \
    g++ \
    make \
    libsqlite3-dev \
    zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY CMakeLists.txt .
COPY third_party/ third_party/
COPY src/ src/
COPY include/ include/

RUN cmake -B build -DCMAKE_BUILD_TYPE=Release && \
    cmake --build build --config Release --target routing_engine --parallel 4 && \
    strip --strip-unneeded build/routing_engine*.so || true

# ==========================================
# STAGE 2: Shared Slim Python Runtime Base
# ==========================================
FROM python:3.10-slim AS runtime-base

RUN apt-get update && apt-get install -y --no-install-recommends \
    libsqlite3-0 \
    libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-base.txt .
RUN pip install --no-cache-dir -r requirements-base.txt && \
    find /usr/local/lib/python3.10/site-packages -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

ENV SERVICE_APP=app.main:app \
    SERVICE_PORT=8000

EXPOSE 8000 8001 8002 8003

CMD ["sh", "-c", "if [ \"$SERVICE_APP\" = \"app.main:app\" ] && [ -x ./init-data.sh ]; then exec ./init-data.sh; else target=\"${SERVICE_APP#uvicorn }\"; exec uvicorn \"$target\" --host 0.0.0.0 --port \"$SERVICE_PORT\" --workers 1 --loop uvloop --http httptools; fi"]

# ==========================================
# STAGE 3A: map-matrix-service (Slim)
# ==========================================
FROM runtime-base AS runner-map

COPY --from=builder /app/build/routing_engine*.so ./build/
COPY config/ config/
COPY app/batcher.py app/coverage.py app/
COPY app/routing/ app/routing/
COPY app/services/ app/services/
COPY app/clients/ app/clients/

ENV SERVICE_APP=app.services.map_matrix_app:app \
    SERVICE_PORT=8001

# ==========================================
# STAGE 3B: vrp-solver-service (Slim)
# ==========================================
FROM runtime-base AS runner-vrp

COPY requirements-vrp.txt .
RUN pip install --no-cache-dir -r requirements-vrp.txt && \
    find /usr/local/lib/python3.10/site-packages -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

COPY --from=builder /app/build/routing_engine*.so ./build/
COPY config/ config/
COPY app/batcher.py app/coverage.py app/
COPY app/routing/ app/routing/
COPY app/services/ app/services/
COPY app/clients/ app/clients/
COPY app/vrp/ app/vrp/

ENV SERVICE_APP=app.services.vrp_app:app \
    SERVICE_PORT=8002

# ==========================================
# STAGE 3C: weather-ml-service (Slim)
# ==========================================
FROM runtime-base AS runner-weather

COPY requirements-weather.txt .
RUN pip install --no-cache-dir -r requirements-weather.txt && \
    find /usr/local/lib/python3.10/site-packages -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

COPY config/ config/
COPY models/ models/
COPY app/services/ app/services/
COPY app/weather/ app/weather/

ENV SERVICE_APP=app.services.weather_app:app \
    SERVICE_PORT=8003

# ==========================================
# STAGE 4: Full Monolith Runner (Fallback)
# ==========================================
FROM runner-weather AS runner

COPY requirements-vrp.txt .
RUN pip install --no-cache-dir -r requirements-vrp.txt && \
    find /usr/local/lib/python3.10/site-packages -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true

COPY --from=builder /app/build/routing_engine*.so ./build/
COPY app/ app/
COPY init-data.sh .
RUN sed -i 's/\r$//' init-data.sh && chmod +x init-data.sh
