FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY mailmind ./mailmind
ENV PYTHONUNBUFFERED=1
EXPOSE 8000 8501
# default: the API; the compose file overrides the command for the UI
CMD ["python", "-m", "mailmind.api"]
