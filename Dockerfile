FROM python:3.12-slim
WORKDIR /app
COPY competitionops ./competitionops
ENV HOST=0.0.0.0 PORT=8765 COMPOPS_DB=/tmp/compops.db
EXPOSE 8765
CMD ["python3", "-m", "competitionops.app"]
