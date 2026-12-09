# syntax=docker/dockerfile:1
# Один Dockerfile для всех фронтендов. Сборка из каталога frontend:
#   docker build --build-arg PACKAGE=mfe-booking frontend
#
# Стадия build одна на все образы: пакеты ставятся один раз, фронтенды
# собираются по очереди одним процессом. compose собирает образы разом,
# и BuildKit выполняет одинаковую стадию один раз — остальные образы берут
# её результат. Девять установок и сборок одновременно слабой машине
# не по силам: не хватает памяти, и она перестаёт отвечать.
FROM node:24-alpine AS build
WORKDIR /src
COPY . .
RUN --mount=type=cache,target=/root/.npm,sharing=locked npm ci --no-audit --no-fund
RUN npm run build


# Образ фронтенда — nginx с папкой dist своего пакета.
FROM nginx:1.30.6-alpine
ARG PACKAGE
COPY packages/${PACKAGE}/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /src/packages/${PACKAGE}/dist /usr/share/nginx/html
