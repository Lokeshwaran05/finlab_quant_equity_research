// Sample queries. Each one was run against the indiamarket database.
// Add one full, verified query here whenever a query is checked.
// Run `:use indiamarket` in Neo4j Browser first.

// Companies and the indexes they belong to (MEMBER_OF links Company -> Index).
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) RETURN c, r, i LIMIT 50;

// Every index with its number of current members.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.name AS index_name, count(c) AS companies ORDER BY companies, index_name;

// One index as a picture: its companies and their sectors. Change the index name as needed.
MATCH (i:Index {name: 'Nifty Midcap Select'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN i, r, c, s, x;

// Everything known about one company: indices, sector and cap.
MATCH (c:Company {symbol: 'RELIANCE'})-[r:MEMBER_OF|IN_SECTOR|HAS_CAP]->(x) WHERE r.`to` IS NULL
RETURN c, r, x;

// Sector mix of one index.
MATCH (:Index {name: 'Nifty Smallcap 250'})<-[r:MEMBER_OF]-(c:Company)-[s:IN_SECTOR]->(x:Sector)
WHERE r.`to` IS NULL AND s.`to` IS NULL
RETURN x.name AS sector, count(c) AS companies ORDER BY companies DESC, sector;

// Indices, different companies and links in each category.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index) WHERE r.`to` IS NULL
RETURN i.category AS category, count(DISTINCT i) AS indices,
       count(DISTINCT c) AS companies, count(r) AS links ORDER BY category;

// Companies in the most strategy indices.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Strategy'}) WHERE r.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, count(i) AS strategy_indices
ORDER BY strategy_indices DESC, symbol LIMIT 10;

// Companies in two indices at once.
MATCH (a:Index {name: 'Nifty India Defence'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {name: 'Nifty500 Momentum 50'})
WHERE x.`to` IS NULL AND y.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company ORDER BY symbol;

// How much of Nifty Bank is in other sectoral indices.
MATCH (a:Index {name: 'Nifty Bank'})<-[x:MEMBER_OF]-(c:Company)-[y:MEMBER_OF]->(b:Index {category: 'Sectoral'})
WHERE x.`to` IS NULL AND y.`to` IS NULL AND a <> b
RETURN b.name AS other_index, count(c) AS shared ORDER BY shared DESC, other_index;

// Listed companies that are in no index.
MATCH (c:Company {listed: true}) WHERE NOT EXISTS { (c)-[r:MEMBER_OF]->(:Index) WHERE r.`to` IS NULL }
RETURN count(c) AS companies_in_no_index;

// All sectoral indices with their companies, as a picture.
MATCH (c:Company)-[r:MEMBER_OF]->(i:Index {category: 'Sectoral'}) WHERE r.`to` IS NULL
RETURN c, r, i LIMIT 300;
