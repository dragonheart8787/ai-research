# Throwaway image for the bind-mount era real-container tests (tests/test_container_real.py). It holds NO agent code and NO credentials:
# only alpine's busybox applets (id, touch, grep, env, ls, wget). Every base image is pinned by digest (tests/test_docker_config.py checks it):
#   docker build -t airos-local/test:dev docker/test-image
FROM alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
USER 10001:10001
