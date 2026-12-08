ARG FREQTRADE_VERSION=stable
FROM freqtradeorg/freqtrade:${FREQTRADE_VERSION}
# Freqtrade ships no Postgres driver; the strategy's entry guard and --db-url need psycopg 3.
RUN pip install --user --no-cache-dir "psycopg[binary]>=3.2,<4"
