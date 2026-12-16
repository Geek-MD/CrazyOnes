FROM rust:1.100-bookworm AS build
WORKDIR /src
COPY Cargo.toml Cargo.lock ./
COPY src/ src/
COPY assets/ assets/
COPY translations/ translations/
COPY CHANGELOG.md ./
RUN cargo build --release --locked

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /src/target/release/crazyones /usr/local/bin/crazyones
ENTRYPOINT ["crazyones"]
CMD ["monitor"]
