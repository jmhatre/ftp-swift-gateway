FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ftp_swift_server.py .

EXPOSE 2121
EXPOSE 60000-60100

CMD ["python", "ftp_swift_server.py"]
