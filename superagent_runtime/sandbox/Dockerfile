FROM python:3.13-slim
COPY count_lines.py /count_lines.py
COPY shell.py /shell.py
USER 65534:65534
ENTRYPOINT ["python", "-I", "-B", "/count_lines.py"]
