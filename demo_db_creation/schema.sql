-- ============================================================
-- Database Schema - CombatAI Geospatial Information System
-- Requires: PostgreSQL + PostGIS + pg_trgm
-- ============================================================

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ============================================================
-- Schema 1: Forces (כוחות)
-- Upsert table; searches run on normalized_name.
-- geography is geometry (usually POINT, rarely tiny POLYGON for
-- manually-pinned forces — those are handled externally as centroid).
-- timestamp is Unix epoch in milliseconds.
-- ============================================================

CREATE TABLE forces (
    id              BIGSERIAL       PRIMARY KEY,
    name            TEXT            NOT NULL,
    normalized_name TEXT,
    geography       GEOMETRY(GEOMETRY, 4326),
    timestamp       BIGINT,                          -- Unix ms since 1970
    type            TEXT            CHECK (type IN ('ט120','ט175','נ200','נ500','ח7')),
    company         TEXT,                            -- free text, e.g. "א", "ב13"
    gdud            TEXT,                            -- closed list; joins sector_boundaries.name
    hativa          TEXT                             -- closed list; joins sector_boundaries.name
);

-- Unique constraint on normalized_name only for non-manually-pinned forces.
-- Manually-pinned forces (free-text name, no z/y/x format) may duplicate,
-- so uniqueness is not enforced at the DB level.

CREATE INDEX idx_forces_normalized_name   ON forces (normalized_name);
CREATE INDEX idx_forces_normalized_trgm   ON forces USING GIN (normalized_name gin_trgm_ops);
CREATE INDEX idx_forces_geography         ON forces USING GIST (geography);
CREATE INDEX idx_forces_gdud              ON forces (gdud);
CREATE INDEX idx_forces_hativa            ON forces (hativa);
CREATE INDEX idx_forces_type              ON forces (type);
CREATE INDEX idx_forces_timestamp         ON forces (timestamp);


-- ============================================================
-- Schema 2: Sector Boundaries (גבולות גזרה)
-- Each row owns a WKT POLYGON that represents a unit's sector.
-- Higher echelons' polygons are the spatial UNION of their
-- subordinate echelons' polygons.
-- lut is a real timestamptz (not epoch ms, per the examples).
-- ============================================================

CREATE TABLE sector_boundaries (
    id              TEXT            PRIMARY KEY,     -- random unique string
    name            TEXT            NOT NULL,        -- unit name; matches forces.gdud / forces.hativa
    eshelon_name    TEXT            CHECK (eshelon_name IN ('אוגדה','חטיבה','גדוד','פלוגה')),
    geometry_wkt    GEOMETRY(GEOMETRY, 4326),        -- POLYGON (or MULTIPOLYGON for union rows)
    lut             TIMESTAMPTZ,                     -- last update time
    unit_name       TEXT                             -- parent unit name (one echelon up)
);

CREATE INDEX idx_sb_name              ON sector_boundaries (name);
CREATE INDEX idx_sb_name_trgm         ON sector_boundaries USING GIN (name gin_trgm_ops);
CREATE INDEX idx_sb_geometry          ON sector_boundaries USING GIST (geometry_wkt);
CREATE INDEX idx_sb_eshelon           ON sector_boundaries (eshelon_name);
CREATE INDEX idx_sb_unit_name         ON sector_boundaries (unit_name);


-- ============================================================
-- Schema 3: Settlements (ישובים)
-- geojson_position may be POLYGON or MULTIPOLYGON.
-- area is in square meters.
-- ============================================================

CREATE TABLE settlements (
    id              BIGSERIAL       PRIMARY KEY,
    name            TEXT            NOT NULL,
    geojson_position GEOMETRY(GEOMETRY, 4326),
    country         TEXT            CHECK (country IN ('ציון','ארקדיה')),
    type            TEXT            CHECK (type IN ('עיר','כפר','עירה','מאחז','כפר קטן')),
    area            BIGINT                           -- square meters
);

CREATE INDEX idx_settlements_name         ON settlements (name);
CREATE INDEX idx_settlements_name_trgm    ON settlements USING GIN (name gin_trgm_ops);
CREATE INDEX idx_settlements_position     ON settlements USING GIST (geojson_position);
CREATE INDEX idx_settlements_country      ON settlements (country);
CREATE INDEX idx_settlements_type         ON settlements (type);


-- ============================================================
-- Helper view: enrich each force with its sector boundary polygon.
-- A force belongs to its gdud's sector; if no gdud polygon exists,
-- fall back to hativa sector.
-- ============================================================

CREATE VIEW forces_with_sector AS
SELECT
    f.id,
    f.name,
    f.normalized_name,
    f.geography,
    f.timestamp,
    f.type,
    f.company,
    f.gdud,
    f.hativa,
    COALESCE(sb_gdud.geometry_wkt, sb_hativa.geometry_wkt)  AS sector_geometry,
    COALESCE(sb_gdud.name,         sb_hativa.name)          AS sector_name,
    COALESCE(sb_gdud.eshelon_name, sb_hativa.eshelon_name)  AS sector_eshelon
FROM forces f
LEFT JOIN sector_boundaries sb_gdud    ON sb_gdud.name    = f.gdud
LEFT JOIN sector_boundaries sb_hativa  ON sb_hativa.name  = f.hativa;


-- ============================================================
-- Example spatial queries
-- ============================================================

-- 1. Forces within 1 km of a given point (lon=34.9, lat=32.1)
-- SELECT name, type, ST_AsText(geography) AS location
-- FROM forces
-- WHERE ST_DWithin(
--     geography::geography,
--     ST_SetSRID(ST_MakePoint(34.9, 32.1), 4326)::geography,
--     1000  -- metres
-- );

-- 2. Settlements within 30 km of a named force
-- SELECT s.name, ST_Distance(f.geography::geography, s.geojson_position::geography) AS dist_m
-- FROM forces f
-- JOIN settlements s ON ST_DWithin(f.geography::geography, s.geojson_position::geography, 30000)
-- WHERE f.normalized_name = 'חללית פיקוד חץ'
-- ORDER BY dist_m;

-- 3. All forces belonging to battalion 'גד'' חיר 13' with their sector boundaries
-- SELECT f.name, f.type, ST_AsText(sb.geometry_wkt) AS sector
-- FROM forces f
-- JOIN sector_boundaries sb ON sb.name = f.gdud
-- WHERE f.gdud = 'גד'' חיר 13';
