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

# Settings: the cloud corvo.toml and every bundled course's course.toml (nothing else
# from courses/; see .dockerignore). corvo's local copies of app-made courses (first line
# "# corvo: fetched from ...") are dropped: storage is their source of truth, and a
# bundled copy would shadow it. infra/app.py checks the set against infra/targets.json.
# Copied to /tmp at startup (aws_lambda.py).
COPY infra/corvo.cloud.toml ${LAMBDA_TASK_ROOT}/bundle/corvo.toml
COPY courses/ ${LAMBDA_TASK_ROOT}/bundle/courses/
RUN cd ${LAMBDA_TASK_ROOT}/bundle/courses && for f in */course.toml; do \
      if head -n 1 "$f" | grep -q '^# corvo: fetched from '; then rm -r "$(dirname "$f")"; fi; \
    done; ls ${LAMBDA_TASK_ROOT}/bundle/courses
ENV CORVO_BUNDLE=${LAMBDA_TASK_ROOT}/bundle

WORKDIR ${LAMBDA_TASK_ROOT}
CMD ["corvo.aws_lambda.work"]
