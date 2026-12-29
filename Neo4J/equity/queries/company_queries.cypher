// How many nodes of each kind the graph holds.
USE indiamarket
MATCH (n) RETURN labels(n)[0] AS kind, count(n) AS how_many ORDER BY kind;

// Every company in one group today. Change the group name on the first line.
USE indiamarket
WITH 'Tata' AS wanted
MATCH (c:Company)-[p:PART_OF]->(g:`Group` {name: wanted})
WHERE p.`to` IS NULL
OPTIONAL MATCH (c)-[k:HAS_CAP]->(cap:Cap) WHERE k.`to` IS NULL
OPTIONAL MATCH (c)-[s:IN_SECTOR]->(sector:Sector) WHERE s.`to` IS NULL
RETURN c.symbol AS symbol, c.name AS company, cap.name AS cap, sector.name AS sector
ORDER BY symbol;

// Who owns a company, directly or through others, using only the newest filing for each pair.
USE indiamarket
WITH 'TATATECH' AS wanted
MATCH path = (owner:Company)-[:OWNS*1..5]->(c:Company {symbol: wanted})
WHERE all(r IN relationships(path) WHERE NOT EXISTS {
  MATCH (a:Company)-[newer:OWNS]->(b:Company)
  WHERE a = startNode(r) AND b = endNode(r) AND newer.as_of > r.as_of
})
RETURN [n IN nodes(path) | n.name] AS chain,
       [r IN relationships(path) | r.percent] AS percents,
       [r IN relationships(path) | toString(r.as_of)] AS as_of
ORDER BY size(chain);

// Mid-cap IT companies in the Nifty 500 that are not in a group you already hold.
// "group unknown" means nobody has checked, not that the company has no group.
USE indiamarket
WITH ['Tata'] AS held
MATCH (c:Company)-[k:HAS_CAP]->(:Cap {name: 'Mid'}) WHERE k.`to` IS NULL
MATCH (c)-[s:IN_SECTOR]->(:Sector {name: 'Information Technology'}) WHERE s.`to` IS NULL
MATCH (c)-[m:MEMBER_OF]->(:`Index` {name: 'Nifty 500'}) WHERE m.`to` IS NULL
OPTIONAL MATCH (c)-[p:PART_OF]->(g:`Group`) WHERE p.`to` IS NULL
WITH c, held, collect(g.name) AS groups
WHERE none(name IN groups WHERE name IN held)
RETURN c.symbol AS symbol, c.name AS company,
       CASE WHEN size(groups) = 0 THEN 'group unknown' ELSE groups[0] END AS business_group
ORDER BY symbol;
