// Uniqueness constraints only, so this also runs on Neo4j Community Edition.
CREATE CONSTRAINT company_id IF NOT EXISTS FOR (c:Company) REQUIRE c.company_id IS UNIQUE;
CREATE CONSTRAINT company_isin IF NOT EXISTS FOR (c:Company) REQUIRE c.isin IS UNIQUE;
CREATE CONSTRAINT group_name IF NOT EXISTS FOR (g:`Group`) REQUIRE g.name IS UNIQUE;
CREATE CONSTRAINT sector_name IF NOT EXISTS FOR (s:Sector) REQUIRE s.name IS UNIQUE;
CREATE CONSTRAINT cap_name IF NOT EXISTS FOR (k:Cap) REQUIRE k.name IS UNIQUE;
CREATE CONSTRAINT index_name IF NOT EXISTS FOR (i:`Index`) REQUIRE i.name IS UNIQUE;
