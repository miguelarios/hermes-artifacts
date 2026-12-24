
local SAFE = { br=true, b=true, i=true, em=true, strong=true, sub=true, sup=true, kbd=true,
  u=true, s=true, del=true, ins=true, mark=true, small=true, details=true, summary=true, hr=true }
local function safe_tag(t)
  local name = t:match("^%s*</?([%a][%w]*)%s*/?>%s*$")
  return name ~= nil and SAFE[name:lower()] == true
end
-- URL scheme check. Browsers drop leading C0/space and ignore tab/newline inside
-- a scheme, so any control character rejects the target outright, leading spaces
-- are trimmed, and a colon before any / ? # that isn't a clean scheme is rejected.
local function scheme(u)
  if u:find("%c") then return "bad", u end
  local s = u:gsub("^%s+", "")
  local sc = s:match("^([%a][%w+.-]*):")
  if not sc and s:match("^[^/?#]*:") then return "bad", s end
  return sc and sc:lower() or nil, s
end
local function ok_link(u) local sc = scheme(u); return sc == nil or sc == "http" or sc == "https" or sc == "mailto" end
local function ok_img(u)
  local sc, s = scheme(u)
  return sc == nil or sc == "http" or sc == "https" or (sc == "data" and s:lower():match("^data:image/") ~= nil)
end
local function clean(el)
  if el.attr then
    local kv = {}
    for k, v in pairs(el.attr.attributes) do
      if not k:lower():match("^on") and k:lower() ~= "href" and k:lower() ~= "src" then kv[#kv + 1] = {k, v} end
    end
    el.attr = pandoc.Attr(el.attr.identifier, el.attr.classes, kv)
  end
  return el
end
local f = {
  RawBlock = function(el)
    if el.format:match("html") and not safe_tag(el.text) then return pandoc.CodeBlock(el.text) end
  end,
  RawInline = function(el)
    if el.format:match("html") and not safe_tag(el.text) then return pandoc.Code(el.text) end
  end,
  Link = function(el) if not ok_link(el.target) then el.target = "#" end; return clean(el) end,
  Image = function(el) if not ok_img(el.src) then el.src = "" end; return clean(el) end,
}
for _, t in ipairs({"Div", "Span", "Header", "Code", "CodeBlock", "Table", "Cell", "Row", "TableHead", "TableBody", "TableFoot"}) do
  f[t] = clean
end
return { f }
