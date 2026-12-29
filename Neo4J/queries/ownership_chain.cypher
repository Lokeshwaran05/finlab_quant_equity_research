// Who owns a company, directly or through others, using only the newest filing for each pair.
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
