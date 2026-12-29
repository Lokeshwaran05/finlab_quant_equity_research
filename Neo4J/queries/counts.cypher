// How many nodes of each kind the graph holds.
MATCH (n) RETURN labels(n)[0] AS kind, count(n) AS how_many ORDER BY kind;
