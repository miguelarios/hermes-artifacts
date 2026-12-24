
function Image(el)
  local s = el.src:gsub("%%(%x%x)", function(h) return string.char(tonumber(h, 16)) end)
  if s == "" or s:match("^%a[%w+.-]*:") or s:match("^[/\\\\~]") or s:find("..", 1, true) or s:find("\\", 1, true) then
    return el.caption
  end
end
