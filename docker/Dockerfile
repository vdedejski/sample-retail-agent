FROM python:3.13-slim

WORKDIR /app

COPY requirements.txt requirements-langfuse.txt ./
# Include the Langfuse SDK so the containerized app can send trace trees to the
# in-compose Langfuse (over the shared network).
RUN pip install --no-cache-dir -r requirements.txt -r requirements-langfuse.txt

COPY . .

EXPOSE 8000
CMD ["uvicorn", "src.server:app", "--host", "0.0.0.0", "--port", "8000"]
