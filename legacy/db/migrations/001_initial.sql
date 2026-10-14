-- ============================================================
-- Multi-User SAS Content Agent — Initial Schema
-- Run this in the Supabase SQL editor
-- ============================================================

-- Employees who register
CREATE TABLE IF NOT EXISTS users (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email        TEXT NOT NULL UNIQUE,
    full_name    TEXT NOT NULL,
    verified     BOOLEAN DEFAULT FALSE,
    verify_token TEXT,
    created_at   TIMESTAMPTZ DEFAULT now()
);

-- Each user's content subscription
CREATE TABLE IF NOT EXISTS subscriptions (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           UUID REFERENCES users(id) ON DELETE CASCADE,
    interest_topics   TEXT[],
    interest_products TEXT[],
    interest_freetext TEXT,
    interest_profile  TEXT,            -- LLM-generated structured profile
    interest_hash     TEXT,            -- SHA-256 of the profile for dedup
    frequency         TEXT NOT NULL DEFAULT 'daily',
    is_active         BOOLEAN DEFAULT TRUE,
    created_at        TIMESTAMPTZ DEFAULT now()
);

-- Cached scraped articles
CREATE TABLE IF NOT EXISTS scraped_articles (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    url         TEXT NOT NULL,
    title       TEXT NOT NULL,
    author      TEXT,
    excerpt     TEXT,
    source      TEXT,
    topics      TEXT[],
    published   DATE,
    scraped_at  TIMESTAMPTZ DEFAULT now(),
    UNIQUE(url, published)
);

-- Cached LLM analysis results (per article × interest profile)
CREATE TABLE IF NOT EXISTS analysis_cache (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    article_id       UUID REFERENCES scraped_articles(id) ON DELETE CASCADE,
    interest_hash    TEXT NOT NULL,
    is_relevant      BOOLEAN,
    relevance_score  INT,
    relevance_reason TEXT,
    llm_summary      TEXT,
    analyzed_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(article_id, interest_hash)
);

-- Track sent digests
CREATE TABLE IF NOT EXISTS digest_log (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id       UUID REFERENCES users(id),
    sent_at       TIMESTAMPTZ DEFAULT now(),
    article_count INT,
    status        TEXT DEFAULT 'sent'
);

-- Indexes for performance
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);
CREATE INDEX IF NOT EXISTS idx_subscriptions_user ON subscriptions(user_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_hash ON subscriptions(interest_hash);
CREATE INDEX IF NOT EXISTS idx_scraped_articles_published ON scraped_articles(published);
CREATE INDEX IF NOT EXISTS idx_analysis_cache_hash ON analysis_cache(interest_hash);
CREATE INDEX IF NOT EXISTS idx_digest_log_user ON digest_log(user_id);
CREATE INDEX IF NOT EXISTS idx_digest_log_sent ON digest_log(sent_at);
