# Build the web page, then serve it from the FastAPI app. Node is only needed for this stage.
FROM node:24-bookworm-slim AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY gexlab/ gexlab/
COPY fixtures/ fixtures/
COPY --from=web /src/web/dist web/dist
EXPOSE 8240
# 0.0.0.0 is required inside the container. Host publishing stays 127.0.0.1.
CMD ["python", "-m", "uvicorn", "gexlab.api:app", "--host", "0.0.0.0", "--port", "8240"]
