FROM alpine:3.23
# Both can point at a nearby mirror. apk still checks Alpine's signatures and
# npm still checks the hashes in package-lock.json.
ARG APK_MIRROR=https://dl-cdn.alpinelinux.org/alpine
ARG NPM_REGISTRY=https://registry.npmjs.org
RUN sed -i "s#https://dl-cdn.alpinelinux.org/alpine#$APK_MIRROR#" /etc/apk/repositories \
    && apk add --no-cache chromium nodejs npm font-noto-cjk && adduser -D -u 11001 operator
WORKDIR /app
COPY package*.json ./
RUN npm ci --registry="$NPM_REGISTRY" --ignore-scripts --no-audit --no-fund && npm cache clean --force
COPY server.cjs outline.cjs ./
COPY desk ./desk
USER operator
ENV HOME=/profile
CMD ["node","server.cjs"]
