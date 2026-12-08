# The judge image (plan 9.3, D-270): C, C++, Java and Python for DockerRunner (app/e1_execution/docker_runner.py).
# Build it from the repository's root:  docker build -t judge-c:1 sandbox/
# The base is pinned by digest, so every machine builds from the same Debian release.
FROM debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

# gcc, g++ and libc6-dev: C17 and C++17. openjdk-17-jdk-headless: javac and java (a JDK of 9 or newer has the
# launcher's --dry-run, D-146). python3: Python 3. procps: kill and pgrep for the runner's kills and stops. time: GNU
# time, which measures each command's peak memory. The JDK's packages link manual pages into /usr/share/man/man1,
# which the slim image does not have, so it is made first.
RUN mkdir -p /usr/share/man/man1 \
 && apt-get update \
 && apt-get install -y --no-install-recommends gcc g++ libc6-dev openjdk-17-jdk-headless python3 procps time \
 && rm -rf /var/lib/apt/lists/*

# Java prints in the platform's encoding: UTF-8, since the judge compares bytes (D-147).
ENV LANG=C.UTF-8
# DockerRunner runs every job command as 65534 and its own idle processes as 65533 (D-264): this is only the default.
USER 65534:65534
WORKDIR /out
