-- Read-only fixture inventory used in rehearsal evidence.
SELECT 'users=' || count(*) FROM users WHERE username LIKE 'rehearsal-%';
SELECT 'plans=' || count(*) FROM server_plans WHERE slug = 'rehearsal-cpu';
SELECT 'environments=' || count(*) FROM environment_templates WHERE slug = 'rehearsal-environment';
SELECT 'volumes=' || count(*) FROM volumes WHERE id = '55555555-5555-4555-8555-555555555555';
SELECT 'servers=' || count(*) FROM servers WHERE id = '66666666-6666-4666-8666-666666666666';
SELECT 'queued_launches=' || count(*) FROM server_queue WHERE id = '77777777-7777-4777-8777-777777777777';
SELECT 'active_servers=' || count(*) FROM servers WHERE id = '66666666-6666-4666-8666-666666666666' AND status IN ('pending', 'starting', 'running');
SELECT 'active_launches=' || count(*) FROM server_queue WHERE id = '77777777-7777-4777-8777-777777777777' AND status IN ('pending', 'starting');
