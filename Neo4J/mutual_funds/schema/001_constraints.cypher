// The mutual fund database. Uniqueness constraints only, as in the company graph.
CREATE CONSTRAINT fund_house_name IF NOT EXISTS FOR (h:FundHouse) REQUIRE h.name IS UNIQUE;
CREATE CONSTRAINT scheme_id IF NOT EXISTS FOR (s:Scheme) REQUIRE s.scheme_id IS UNIQUE;
CREATE CONSTRAINT fund_category_name IF NOT EXISTS FOR (c:FundCategory) REQUIRE c.name IS UNIQUE;
CREATE CONSTRAINT plan_amfi_code IF NOT EXISTS FOR (p:Plan) REQUIRE p.amfi_code IS UNIQUE;
CREATE CONSTRAINT plan_isin IF NOT EXISTS FOR (p:Plan) REQUIRE p.isin IS UNIQUE;
CREATE CONSTRAINT plan_isin_reinvestment IF NOT EXISTS
FOR (p:Plan) REQUIRE p.isin_reinvestment IS UNIQUE;
CREATE CONSTRAINT security_isin IF NOT EXISTS FOR (s:Security) REQUIRE s.isin IS UNIQUE;
CREATE CONSTRAINT company_id IF NOT EXISTS FOR (c:Company) REQUIRE c.company_id IS UNIQUE;
CREATE CONSTRAINT group_name IF NOT EXISTS FOR (g:Group) REQUIRE g.name IS UNIQUE;
