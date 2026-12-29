// Mid-cap IT companies in the Nifty 500 that are not in a group you already hold.
// "group unknown" means nobody has checked, not that the company has no group.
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
