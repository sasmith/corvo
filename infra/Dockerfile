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
# bundled copy would shadow it. infra/app.py checks the set against infra/targets.local.json
# (corvo's is empty: every course lives in storage). courses/ may be missing or hold no
# course.toml (a fresh worktree), so the context is copied whole (.dockerignore keeps it
# small) rather than COPY courses/, which fails when nothing matches.
# Copied to /tmp at startup (aws_lambda.py).
COPY . /ctx
RUN mkdir -p ${LAMBDA_TASK_ROOT}/bundle/courses \
 && cp /ctx/infra/corvo.cloud.toml ${LAMBDA_TASK_ROOT}/bundle/corvo.toml \
 && if [ -d /ctx/courses ]; then cp -R /ctx/courses/. ${LAMBDA_TASK_ROOT}/bundle/courses/; fi \
 && rm -rf /ctx \
 && cd ${LAMBDA_TASK_ROOT}/bundle/courses && for f in */course.toml; do \
      [ -f "$f" ] || continue; \
      if head -n 1 "$f" | grep -q '^# corvo: fetched from '; then rm -r "$(dirname "$f")"; fi; \
    done; echo "bundled courses: $(ls)"
ENV CORVO_BUNDLE=${LAMBDA_TASK_ROOT}/bundle
# [accounts] admin_email's default (config.AccountsConfig): kept out of the public repo,
# passed by the CDK app from the target in infra/targets.local.json.
ARG CORVO_ADMIN_EMAIL=""
ENV CORVO_ADMIN_EMAIL=${CORVO_ADMIN_EMAIL}

WORKDIR ${LAMBDA_TASK_ROOT}
CMD ["corvo.aws_lambda.work"]
