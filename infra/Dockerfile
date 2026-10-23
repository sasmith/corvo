# Lambda image for the dispatcher and the worker (infra/stack.py picks the handler).
# Build context: the repo root. ffmpeg comes with imageio-ffmpeg and the Typst
# compiler (with its embedded fonts) with the typst wheel, so no system packages.
FROM public.ecr.aws/lambda/python:3.12

COPY --from=ghcr.io/astral-sh/uv:0.11 /uv /bin/uv

WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
RUN uv export --frozen --no-dev --extra aws --no-emit-project --no-hashes -o requirements.txt \
 && uv pip install --no-cache --python /var/lang/bin/python3 --target "${LAMBDA_TASK_ROOT}" \
      -r requirements.txt
COPY src ./src
RUN uv pip install --no-cache --no-deps --python /var/lang/bin/python3 \
      --target "${LAMBDA_TASK_ROOT}" . \
 && rm -rf /build

# Settings: the cloud comenius.toml and every course's course.toml (nothing else from
# courses/; see .dockerignore). Copied to /tmp at startup (aws_lambda.py).
COPY infra/comenius.cloud.toml ${LAMBDA_TASK_ROOT}/bundle/comenius.toml
COPY courses/ ${LAMBDA_TASK_ROOT}/bundle/courses/
ENV COMENIUS_BUNDLE=${LAMBDA_TASK_ROOT}/bundle

WORKDIR ${LAMBDA_TASK_ROOT}
CMD ["comenius.aws_lambda.work"]
