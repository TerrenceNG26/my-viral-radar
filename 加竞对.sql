-- ============================================================
-- 加竞对专用。只跑这一段,永远不要重跑 schema.sql 的整段。
-- 账号名:纯账号名,不要 @,不要链接。重复跑不会报错。
--
-- 第二格 tracker 选平台:
--   'IG' = Instagram   账号名就是 instagram.com/ 后面那段
--   'TT' = TikTok      账号名就是 tiktok.com/@ 后面那段(不要 @)
--   'FB' = Facebook    只能是公开「专页 Page」,不能是个人帐号;
--                      账号名就是 facebook.com/ 后面那段;
--                      网址是 profile.php?id=123456 的,就填那串数字 123456
-- ============================================================
insert into competitors (username, tracker, active) values
  ('新竞对1', 'IG', true),
  ('新TikTok竞对', 'TT', true),
  ('新FB专页竞对', 'FB', true)
on conflict do nothing;

-- 想停掉某个竞对(保留数据,只是不再抓):
-- update competitors set active = false where lower(username) = lower('要停的账号名');

-- 看现在在追踪哪些:
-- select username, tracker, active, notes from competitors order by tracker, active desc, username;
