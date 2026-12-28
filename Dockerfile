FROM python:3.13

WORKDIR /app

# Before the code, so that changing the code does not install everything again
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY ./app /app
