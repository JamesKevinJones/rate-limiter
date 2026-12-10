"""Lua scripts run atomically inside Redis.

Each script does its whole read-modify-write in one EVALSHA, so concurrent
workers hitting the same key can never interleave between the read and the write.

ARGV[1] is the current time in ms. Pass -1 to use the Redis server clock
(TIME), which removes clock skew between app workers. Tests pass an explicit time.
"""

_NOW = """
local now = tonumber(ARGV[1])
if now < 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""

# Sliding-window log: one ZSET member per accepted request, scored by time.
# ARGV: now_ms, window_ms, limit, unique member. Returns {allowed, remaining, retry_after_s}.
SLIDING_WINDOW = (
  _NOW
  + """
local key = KEYS[1]
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window_ms)
local count = redis.call('ZCARD', key)

if count < limit then
  redis.call('ZADD', key, now, member)
  redis.call('PEXPIRE', key, window_ms)
  return {1, limit - count - 1, 0}
end

local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_after = math.ceil((tonumber(oldest[2]) + window_ms - now) / 1000)
if retry_after < 1 then
  retry_after = 1
end
return {0, 0, retry_after}
"""
)

# Token bucket: HASH {tokens, ts}. Capacity = limit, refills limit tokens per window.
# ARGV: now_ms, capacity, window_ms. Returns {allowed, remaining, retry_after_s}.
TOKEN_BUCKET = (
  _NOW
  + """
local key = KEYS[1]
local capacity = tonumber(ARGV[2])
local window_ms = tonumber(ARGV[3])
local rate = capacity / window_ms

local state = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end

local elapsed = now - ts
if elapsed < 0 then
  elapsed = 0
end
tokens = math.min(capacity, tokens + elapsed * rate)

local allowed = 0
local retry_after = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  retry_after = math.ceil((1 - tokens) / rate / 1000)
  if retry_after < 1 then
    retry_after = 1
  end
end

redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(math.max(ts, now)))
redis.call('PEXPIRE', key, window_ms + 1000)
return {allowed, math.floor(tokens), retry_after}
"""
)

SCRIPTS: dict[str, str] = {
  "sliding_window": SLIDING_WINDOW,
  "token_bucket": TOKEN_BUCKET,
}
