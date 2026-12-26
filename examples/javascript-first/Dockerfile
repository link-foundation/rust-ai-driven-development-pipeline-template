# The translator and tests run before this build is scheduled by the caller.
FROM rust:1.100.1-slim@sha256:391b75c3f92c9be38199a8c5b93a4e05394f1b33e288aac99f327706f918a578 AS build
WORKDIR /source
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN cargo build --locked
