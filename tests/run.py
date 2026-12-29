"""Read-only Git integration tests. NVIM/SNACKS may override nvim and snacks.nvim paths."""

import json
import os
from pathlib import Path
import subprocess
import tempfile

REPO = Path(__file__).resolve().parents[1]
PREAMBLE = r'''
vim.opt.rtp:prepend(REPO)
vim.cmd.cd(REPO)
vim.cmd.edit(REPO .. '/README.md')
local M = require('git_annotate')
local notices = {}
vim.notify = function(msg, level)
  table.insert(notices, msg)
  if level == vim.log.levels.ERROR then error(msg) end
end
local function wait_for(predicate)
  assert(vim.wait(3000, predicate), vim.inspect(notices))
end
local function sidebar_open() return vim.bo.filetype == 'gitannotate' end
local function open()
  M.annotate()
  wait_for(sidebar_open)
end
local function key(lhs)
  for _, map in ipairs(vim.api.nvim_buf_get_keymap(0, 'n')) do
    if map.lhs == lhs then
      if map.callback then return map.callback() end
      vim.api.nvim_feedkeys(vim.api.nvim_replace_termcodes(map.rhs, true, false, true), 'nx', false)
      return
    end
  end
  error('missing mapping: ' .. lhs)
end
local function windows() return #vim.api.nvim_list_wins() end
-- Hold real process completion callbacks to reproduce races deterministically.
local function hold_exits()
  local system, exits = vim.system, {}
  vim.system = function(command, opts, callback)
    return system(command, opts, function(result)
      vim.schedule(function()
        table.insert(exits, function() callback(result) end)
      end)
    end)
  end
  return function()
    wait_for(function() return #exits > 0 end)
    table.remove(exits, 1)()
    vim.wait(20)
  end
end
'''
CASES = {
    'the sidebar follows background across themes': r'''
local function hl(name) return vim.api.nvim_get_hl(0, {name = name, link = false}) end
vim.o.background = 'dark'
vim.cmd.colorscheme('vim')
open()
assert(hl('GitAnnotateAge1').bg == 0x252830)
vim.o.background = 'light'
assert(vim.g.colors_name == 'vim')
assert(hl('GitAnnotateAge1').bg == 0xedf1f6 and hl('GitAnnotateAge12').bg == 0xffd7a3)
vim.cmd.colorscheme('default')
assert(hl('GitAnnotateAge1').bg == 0xedf1f6 and hl('GitAnnotateAge12').bg == 0xffd7a3)
assert(hl('GitAnnotateUncommitted').bg == hl('DiffAdd').bg)
vim.o.background = 'dark'
vim.cmd.colorscheme('vim')
assert(hl('GitAnnotateAge1').bg == 0x252830 and hl('GitAnnotateAge12').bg == 0x7a4a1a)
key('q')
''',
    'switching between annotate and source synchronizes rows and preserves target columns': r'''
vim.cmd.enew()
local lines, annotations = {}, {}
for i = 1, 30 do
  lines[i] = 'source line with enough columns'
  annotations[i] = {sha = string.rep('a', 40), text = 'Author annotation', author_time = 0}
end
vim.api.nvim_buf_set_lines(0, 0, -1, false, lines)
local other = vim.api.nvim_get_current_win()
vim.cmd.vsplit()
local main = vim.api.nvim_get_current_win()
local source_buf = vim.api.nvim_get_current_buf()
vim.api.nvim_win_set_cursor(main, {2, 7})
M._open_sidebar(annotations, source_buf, main, 1, 2, REPO)
local sidebar = vim.api.nvim_get_current_win()
vim.api.nvim_win_set_cursor(sidebar, {12, 3})
vim.cmd.wincmd('p')
assert(vim.api.nvim_get_current_win() == main)
assert(vim.deep_equal(vim.api.nvim_win_get_cursor(main), {12, 7}))
vim.api.nvim_win_set_cursor(main, {21, 9})
vim.cmd.wincmd('p')
assert(vim.api.nvim_get_current_win() == sidebar)
assert(vim.deep_equal(vim.api.nvim_win_get_cursor(sidebar), {21, 3}))
-- An unrelated window showing the same buffer must not participate.
vim.api.nvim_set_current_win(other)
vim.api.nvim_win_set_cursor(other, {5, 1})
vim.api.nvim_set_current_win(sidebar)
assert(vim.api.nvim_win_get_cursor(sidebar)[1] == 21)
assert(vim.api.nvim_win_get_cursor(main)[1] == 21)
-- Floating windows must not move either paired cursor when returning.
local float_buf = vim.api.nvim_create_buf(false, true)
local float = vim.api.nvim_open_win(float_buf, true, {
  relative = 'editor', row = 1, col = 1, width = 20, height = 3, style = 'minimal',
})
vim.api.nvim_win_close(float, true)
vim.api.nvim_set_current_win(sidebar)
assert(vim.api.nvim_win_get_cursor(sidebar)[1] == 21)
assert(vim.api.nvim_win_get_cursor(main)[1] == 21)
-- Edits can make either side shorter than the row being transferred.
vim.api.nvim_buf_set_lines(source_buf, 5, -1, false, {})
vim.api.nvim_set_current_win(main)
assert(vim.api.nvim_win_get_cursor(main)[1] == 5)
vim.api.nvim_buf_set_lines(source_buf, 5, -1, false, lines)
vim.api.nvim_win_set_cursor(main, {35, 9})
vim.api.nvim_set_current_win(sidebar)
assert(vim.api.nvim_win_get_cursor(sidebar)[1] == 30)
key('q')
for _, autocmd in ipairs(vim.api.nvim_get_autocmds({})) do
  assert(not (autocmd.group_name or ''):match('^GitAnnotateSync'))
end
''',
    'commit navigation visits only first occurrences and synchronizes both windows': r'''
local main = vim.api.nvim_get_current_win()
local annotations = {}
for i, sha in ipairs({'a', 'a', 'b', 'b', 'a', 'c', 'c', 'b', 'd', 'a'}) do
  annotations[i] = {sha=sha, text=sha, author_time=0, uncommitted=false}
end
M._open_sidebar(annotations, vim.api.nvim_get_current_buf(), main, 1, 1, REPO)
local sidebar = vim.api.nvim_get_current_win()
local function move(lhs, expected)
  key(lhs)
  assert(vim.api.nvim_win_get_cursor(sidebar)[1] == expected, lhs .. ': sidebar')
  assert(vim.api.nvim_win_get_cursor(main)[1] == expected, lhs .. ': source')
end
local function position(row)
  vim.api.nvim_win_set_cursor(sidebar, {row, 0})
  vim.api.nvim_win_set_cursor(main, {row, 0})
end
move('[c', 1)
for _, row in ipairs({3, 6, 9, 9}) do move(']c', row) end
for _, row in ipairs({6, 3, 1, 1}) do move('[c', row) end
-- Manual movement inside initial and repeated blocks uses the nearest first occurrence.
position(4)
move('[c', 3)
position(5)
move(']c', 6)
position(8)
move('[c', 6)
position(10)
move(']c', 10)
move('[c', 9)
-- Same-commit navigation still visits repeated blocks.
position(1)
move(']]', 5)
move(']]', 10)
move('[[', 5)
move('[[', 1)
key('q')
-- A file containing just one commit has only one navigation target.
for _, annotation in ipairs(annotations) do annotation.sha = 'a' end
M._open_sidebar(annotations, vim.api.nvim_get_current_buf(), main, 1, 1, REPO)
sidebar = vim.api.nvim_get_current_win()
move(']c', 1)
move('[c', 1)
position(5)
move(']c', 5)
move('[c', 1)
''',
    'repository cwd is retained for blame and K': r'''
vim.cmd.cd('/tmp')
open()
key('K')
wait_for(function() return windows() == 3 end)
vim.cmd('normal! j')
vim.api.nvim_exec_autocmds('CursorMoved', {buffer=0})
assert(windows() == 2)
''',
    'double toggle cancels queued blame; newer request survives': r'''
local release = hold_exits()
M.annotate()
release() -- repository lookup starts blame
M.annotate() -- cancel blame
M.annotate() -- start a newer request
release() -- old blame result must not clear the new request
release() -- new repository lookup
release() -- new blame result
assert(sidebar_open() and windows() == 2)
M.annotate()
assert(windows() == 1)
assert(not vim.wo.scrollbind)
''',
    'buffer replacement during blame drops result': r'''
local release = hold_exits()
M.annotate()
release()
vim.cmd.enew()
release()
assert(windows() == 1 and not sidebar_open())
''',
    'editing during blame drops result': r'''
local release = hold_exits()
M.annotate()
release()
vim.api.nvim_buf_set_lines(0, 0, 0, false, {'unsaved'})
release()
assert(windows() == 1)
''',
    'closed source during blame drops result': r'''
vim.cmd.vsplit()
local main = vim.api.nvim_get_current_win()
local release = hold_exits()
M.annotate()
release()
vim.api.nvim_win_close(main, true)
release()
assert(windows() == 1)
''',
    'window options and closed folds are restored': r'''
local main = vim.api.nvim_get_current_win()
vim.wo.wrap = true
vim.wo.foldmethod = 'manual'
vim.cmd('2,10fold')
open()
assert(not vim.wo[main].foldenable and not vim.wo[main].wrap)
assert(vim.wo[main].scrollbind)
key('<Esc>')
assert(windows() == 1 and vim.wo.wrap and vim.wo.foldenable)
assert(not vim.wo.scrollbind and vim.fn.foldclosed(2) == 2)
-- Restore non-default originals too, across multiple sessions.
vim.wo.foldenable = false
vim.wo.wrap = false
vim.wo.scrollbind = true
open()
key('q')
assert(not vim.wo.foldenable and not vim.wo.wrap and vim.wo.scrollbind)
''',
    'source replacement closes sidebar': r'''
local main = vim.api.nvim_get_current_win()
vim.wo.wrap = true
open()
vim.api.nvim_set_current_win(main)
vim.cmd.enew()
assert(windows() == 1 and vim.wo.wrap and not vim.wo.scrollbind)
''',
    'source replacement closes sidebar even when file is visible elsewhere': r'''
vim.cmd.vsplit()
local main = vim.api.nvim_get_current_win()
open()
vim.api.nvim_set_current_win(main)
vim.cmd.enew()
assert(windows() == 2 and not vim.wo.scrollbind)
for _, win in ipairs(vim.api.nvim_list_wins()) do
  assert(vim.bo[vim.api.nvim_win_get_buf(win)].filetype ~= 'gitannotate')
end
''',
    'closing source also cleans sidebar when file remains visible elsewhere': r'''
vim.cmd.vsplit()
local main = vim.api.nvim_get_current_win()
open()
vim.api.nvim_win_close(main, true)
wait_for(function() return windows() == 1 end)
''',
    'closing the only source leaves an ordinary usable window': r'''
local main = vim.api.nvim_get_current_win()
vim.wo.number = true
vim.wo.wrap = true
open()
vim.api.nvim_win_close(main, true)
wait_for(function() return windows() == 1 and vim.bo.filetype ~= 'gitannotate' end)
assert(vim.bo.buftype == '' and vim.bo.modifiable)
assert(vim.wo.number and vim.wo.wrap and not vim.wo.scrollbind)
''',
    'second K focuses the hover and dismissal leaves no buffers or autocmds': r'''
open()
local before = #vim.api.nvim_list_bufs()
local sidebar = vim.api.nvim_get_current_win()
for i = 1, 3 do
  key('K')
  wait_for(function() return windows() == 3 end)
  assert(vim.api.nvim_get_current_win() == sidebar)
  key('K')
  assert(vim.bo.filetype == 'git' and vim.wo.wrap and not vim.bo.modifiable)
  vim.wait(30) -- deferred leave handlers must preserve the focused hover
  assert(windows() == 3)
  vim.cmd('normal! G')
  key(({ 'q', '<Esc>', 'K' })[i])
  assert(vim.api.nvim_get_current_win() == sidebar)
  assert(windows() == 2 and #vim.api.nvim_list_bufs() == before)
end
key('q')
for _, autocmd in ipairs(vim.api.nvim_get_autocmds({})) do
  assert(not (autocmd.group_name or ''):match('^GitAnnotate'))
end
''',
    'two quick K presses focus the hover after commit info finishes loading': r'''
open()
local release = hold_exits()
key('K')
key('K')
assert(sidebar_open() and windows() == 2)
release()
assert(vim.bo.filetype == 'git' and windows() == 3)
key('q')
assert(sidebar_open() and windows() == 2)
''',
    'leaving a focused commit hover closes it without stealing focus': r'''
local main = vim.api.nvim_get_current_win()
open()
key('K')
wait_for(function() return windows() == 3 end)
key('K')
local buf = vim.api.nvim_get_current_buf()
vim.api.nvim_set_current_win(main)
wait_for(function() return windows() == 2 end)
assert(vim.api.nvim_get_current_win() == main and not vim.api.nvim_buf_is_valid(buf))
''',
    'late hover result cannot reopen after cursor movement': r'''
open()
local before = #vim.api.nvim_list_bufs()
local release = hold_exits()
key('K')
vim.cmd('normal! j')
vim.api.nvim_exec_autocmds('CursorMoved', {buffer=0})
release()
assert(windows() == 2 and #vim.api.nvim_list_bufs() == before)
''',
    'closing sidebar cancels a pending hover': r'''
open()
local release = hold_exits()
key('K')
key('q')
release()
assert(windows() == 1 and #vim.api.nvim_list_bufs() == 1)
''',
    'missing Snacks reports a warning': r'''
open()
key('d')
assert(notices[#notices]:find('requires snacks.nvim', 1, true))
key('O')
assert(notices[#notices] == 'Git annotate: O requires snacks.nvim')
assert(sidebar_open())
''',
}

HISTORY_PREAMBLE = r'''
local History = require('git_annotate.history')
local requests, selected, kills = {}, {}, 0
local function sha(i) return string.format('%040x', i) end
require('git_annotate.history_stream').start = function(opts)
  requests[#requests + 1] = opts
  return function() kills = kills + 1 end
end
local function records(request, first, last)
  for i = first, last do
    local match = i == 205 or i == 407
    request.on_record({sha(i), string.format('%08x', i), '2 minutes ago',
      match and 'Fix [x] issue' or 'Other', match and 'Alice' or 'Bob'})
  end
  request.on_batch()
end
local function history_at(index)
  return History.new({cwd = REPO, sha = sha(index), working = false,
    on_select = function(item) selected[#selected + 1] = item.sha end})
end
'''

CASES['one history stream locates an older commit and ignores results after close'] = HISTORY_PREAMBLE + r'''
local history = history_at(205)
history:load()
assert(requests[1].sha == sha(205))
records(requests[1], 1, 200)
assert(#history.items == 200 and not history.index and #requests == 1)
records(requests[1], 201, 204)
requests[1].on_record({sha(205), '000000cd', 'now', '', 'Author'})
requests[1].on_batch()
assert(history.index == 205 and history.more and #selected == 0)
assert(history.items[205].subject == '(No commit message)')
history:move(-1)
assert(selected[1] == sha(204))
history:move(1)
history:move(1)
assert(#selected == 2 and history.index == 205 and history.pending_move)
history:load()
assert(#requests == 1)
history:close()
records(requests[1], 206, 210)
requests[1].on_exit('late error')
assert(#history.items == 205 and kills == 1 and not history.message)
'''

CASES['stream boundary honors a newer selection and completes a pending older move'] = HISTORY_PREAMBLE + r'''
local history = history_at(1)
history:load()
records(requests[1], 1, 200)
for _ = 1, 200 do history:move(1) end
assert(history.index == 200 and history.pending_move and #requests == 1)
history:move(-1)
records(requests[1], 201, 210)
assert(history.index == 199 and selected[#selected] == sha(199))
for _ = 1, 12 do history:move(1) end
assert(history.index == 210 and history.pending_move)
records(requests[1], 211, 220)
assert(history.index == 211 and not history.pending_move)
requests[1].on_exit()
assert(not history.more)
history:close()
assert(kills == 0)
'''

CASES['newest jumps immediately and oldest waits for the full matching history'] = HISTORY_PREAMBLE + r'''
local history = history_at(5)
history:load()
records(requests[1], 1, 100)
history:jump(false)
assert(history.index == 1 and selected[#selected] == sha(1))
history:jump(true)
assert(history.index == 1 and history.pending_last and #selected == 1)
records(requests[1], 101, 210)
assert(history.index == 1 and history.pending_last)
requests[1].on_exit()
assert(history.index == 210 and not history.pending_last and selected[#selected] == sha(210))
history:jump(false)
assert(history.index == 1)
history:set_filter('alice')
wait_for(function() return not history.filter_next end)
history:jump(true)
assert(history.index == 205 and selected[#selected] == sha(205))
history:jump(false)
history:jump(true)
assert(history.index == 205 and #selected == 4)
history:close()
'''

CASES['a later move cancels a pending oldest jump'] = HISTORY_PREAMBLE + r'''
local history = history_at(5)
history:load()
records(requests[1], 1, 100)
history:jump(true)
history:move(-1)
assert(history.index == 4 and not history.pending_last)
requests[1].on_exit()
assert(history.index == 4 and selected[#selected] == sha(4))
history:close()
'''

CASES['commit filtering processes arriving records and applies the latest literal query'] = HISTORY_PREAMBLE + r'''
local history = history_at(1)
history:load()
records(requests[1], 1, 200)
history:set_filter('ALICE [x]')
wait_for(function() return not history.filter_next end)
assert(#history.visible == 0 and #requests == 1)
records(requests[1], 201, 400)
assert(history.index == 205 and #history.visible == 1 and #requests == 1)
history:set_filter('no-match')
wait_for(function() return not history.filter_next end)
records(requests[1], 401, 410)
requests[1].on_exit()
assert(#history.visible == 0 and not history.more and history.index == 205)
history:set_filter('alice [x]')
wait_for(function() return not history.filter_next end)
assert(#history.visible == 2)
history:move(1)
assert(history.index == 407)
history:move(-1)
assert(history.index == 205)
history:set_filter(sha(407))
wait_for(function() return not history.filter_next end)
assert(#history.visible == 1 and history.index == 407)
history:set_filter('  ', 1)
wait_for(function() return not history.filter_next end)
assert(#history.visible == 410 and history.index == 1 and history.filter == '')
assert(selected[#selected] == sha(1))
history:close()
'''

CASES['large filter scans yield and cancel superseded scans without duplicating arriving records'] = HISTORY_PREAMBLE + r'''
local history = history_at(40000)
history:load()
records(requests[1], 1, 40000)
local matches = history.matches
history.matches = function(...)
  local deadline = vim.uv.hrtime() + 10000
  while vim.uv.hrtime() < deadline do end
  return matches(...)
end
history:set_filter('alice')
assert(history.filter_next, 'large filter blocked until its scan completed')
local input_ran = false
vim.defer_fn(function() input_ran = true end, 1)
history:set_filter('bob', 40000)
records(requests[1], 40001, 40100)
assert(history.index == 40000, 'restore was overwritten before its row was checked')
wait_for(function() return not history.filter_next end)
assert(input_ran and history.index == 40000 and #history.visible == 40098)
for row,index in ipairs(history.visible) do assert(history.positions[index] == row) end
history:set_filter('alice')
assert(history.filter_next)
history:close()
local count = #history.visible
vim.wait(50)
assert(#history.visible == count and kills == 1)
'''

CASES['resuming interrupted history restarts one stream and preserves selection and filter'] = HISTORY_PREAMBLE + r'''
local history=history_at(205)
history:load()
records(requests[1],1,210)
history:move(1)
history:set_filter('bob')
wait_for(function() return not history.filter_next end)
assert(history.index==206)
history:close()
history.closed=false
history:load()
assert(#requests==2 and #history.items==0 and history.filter=='bob')
records(requests[1],211,220)
requests[1].on_exit('stale failure')
assert(#history.items==0 and history.more and not history.message)
records(requests[2],1,200)
assert(not history.index,'an early match replaced the restored selection')
records(requests[2],201,220)
assert(history.index==206 and history.opts.sha==sha(205))
requests[2].on_exit()
history:close()
history.closed=false
history:load()
assert(#requests==2 and #history.items==220 and history.index==206)
history:close()
'''

STREAM_PREAMBLE = r'''
local Stream = require('git_annotate.history_stream')
local spawn, calls, exited, command = vim.uv.spawn, 0, false, nil
local producer
vim.uv.spawn = function(cmd, opts, callback)
  calls = calls + 1
  command = opts.args
  assert(cmd == 'git' and vim.tbl_contains(command, '--all') and vim.tbl_contains(command, '--date-order'))
  for _,arg in ipairs(command) do assert(not arg:match('^--skip=') and not arg:match('^--max-count=')) end
  opts.args = {'-c', producer}
  return spawn('python3', opts, function(...)
    exited = true
    callback(...)
  end)
end
'''

CASES['history stream preserves split UTF-8 fields and reads beyond the old total output limit'] = STREAM_PREAMBLE + r'''
producer = [=[
import os
first = ('%040x' % 1 + '\0abc\0now\0Fix 中文\nsecond line\0Élodie\0').encode()
for value in first:
    os.write(1, bytes([value]))
for i in range(2, 30001):
    os.write(1, ('%040x\0abc\0now\0%s\0Author\0' % (i, 'subject' * 10)).encode())
]=]
local count, done, failure, yielded = 0, false, nil, false
local cancel = Stream.start({cwd=REPO, sha=string.rep('a',40),
  on_record=function(fields)
    count=count+1
    assert(fields[1] == string.format('%040x',count))
    if count==1 then assert(fields[4]=='Fix 中文\nsecond line' and fields[5]=='Élodie') end
  end,
  on_batch=function()
    if not yielded then vim.defer_fn(function() yielded=true end,1) end
  end,
  on_exit=function(err) done=true;failure=err end,
})
wait_for(function() return done end)
assert(not failure, failure)
assert(count==30000 and calls==1 and exited and yielded)
assert(vim.tbl_contains(command,string.rep('a',40)))
cancel()
'''

CASES['closing a history stream stops its producer and queued parsing'] = STREAM_PREAMBLE + r'''
producer = [=[
import os
while True:
    os.write(1, (b'a'*40+b'\0abc\0now\0subject\0author\0')*1000)
]=]
local count, batches, finished = 0, 0, false
local cancel
cancel=Stream.start({cwd=REPO,
  on_record=function() count=count+1 end,
  on_batch=function() batches=batches+1;cancel() end,
  on_exit=function() finished=true end,
})
wait_for(function() return exited end)
local before=count
vim.wait(50)
assert(count>0 and count==before and batches==1 and not finished)
'''

CASES['history stream reports process errors incomplete records and oversized entries'] = STREAM_PREAMBLE + r'''
local function check(source,expected)
  producer=source
  local done, failure=false,nil
  Stream.start({cwd=REPO,on_record=function() end,on_batch=function() end,
    on_exit=function(err) done=true;failure=err end})
  wait_for(function() return done end)
  assert(failure and failure:find(expected,1,true),tostring(failure))
end
check("import sys; sys.stderr.write('broken history'); sys.exit(7)", 'broken history')
check("import os; os.write(1,b'partial')", 'Incomplete Git history record')
check("import os; os.write(1,b'x'*(2*1024*1024+1))", 'History entry exceeds the 2 MiB limit')
check("import os,signal; os.kill(os.getpid(),signal.SIGTERM)", 'terminated by signal')
'''

CASES['history stream limits Git log to the requested pathspec'] = STREAM_PREAMBLE + r'''
producer = 'pass'
local done = false
Stream.start({cwd=REPO, path=':(top,literal)lua/', on_record=function() end, on_batch=function() end,
  on_exit=function() done=true end})
wait_for(function() return done end)
assert(command[#command-1]=='--' and command[#command]==':(top,literal)lua/', vim.inspect(command))
'''

CASES['history reports spawn failure and cancellation suppresses a pending failure callback'] = r'''
local Stream = require('git_annotate.history_stream')
vim.uv.spawn = function() return nil, 'ENOENT' end
local failure
local opts={cwd=REPO,on_record=function() error('unexpected record') end,on_batch=function() end,
  on_exit=function(err) failure=err end}
Stream.start(opts)
wait_for(function() return failure end)
assert(failure:find('ENOENT',1,true))
failure=nil
local cancel=Stream.start(opts)
cancel()
vim.wait(50)
assert(not failure)
'''

SNACKS_PREAMBLE = r'''
vim.o.columns = 160
vim.o.lines = 50
vim.opt.rtp:append(SNACKS)
require('snacks').setup({picker = {enabled = true}, image = {enabled = false}})
local function git(args)
  local command = {'git'}
  vim.list_extend(command, args)
  local result = vim.system(command, {cwd = REPO, text = true}):wait()
  assert(result.code == 0, result.stderr)
  return vim.trim(result.stdout)
end
local function preview_title(picker)
  return picker.preview.title or ''
end
local function expected_files_title(ref)
  local fields = vim.split(git({'show', '--no-patch', '--format=%an%x00%at', ref}), '\0')
  local timestamp = tonumber(fields[2])
  local date = os.date('*t', timestamp)
  local time = os.date('%H:%M', timestamp)
  if os.date('%Y-%m-%d', timestamp) == os.date('%Y-%m-%d') then
    return fields[1] .. '  Today ' .. time
  end
  return string.format('%s  %d/%d/%d, %s', fields[1], date.year, date.month, date.day, time)
end
local function history_win(picker)
  for _, win in pairs(picker.layout.box_wins) do
    if win:buf_valid() and vim.b[win.buf].git_annotate_history then return win end
  end
  error('missing commit history')
end
local function selected_commit(picker)
  local win = history_win(picker)
  local row = vim.api.nvim_win_get_cursor(win.win)[1]
  local line = vim.api.nvim_buf_get_lines(win.buf, row - 1, row, false)[1]
  local sha = line:match(' (%x%x%x%x%x%x%x+) ')
  return sha and git({'rev-parse', sha}):sub(1, 8)
end
local function history_loaded(picker)
  wait_for(function() return selected_commit(picker) or
    history_win(picker):text():find('▶ Working Tree', 1, true) end)
end
local function diff_loaded(picker)
  wait_for(function() return not picker:is_active() and picker.preview.win:buf_valid() and
    picker.preview.win:text() ~= '' and not picker.preview.win:text():match('^Loading') and
    not vim.b[picker.preview.win.buf].git_annotate_rendering end)
end
local function open_picker(sha)
  sha = sha or git({'rev-parse', 'HEAD'})
  M._open_sidebar({{sha = sha, text = 'Test commit', author_time = os.time()}},
    vim.api.nvim_get_current_buf(), vim.api.nvim_get_current_win(), 1, 1, REPO)
  key('d')
  local picker
  wait_for(function()
    picker = Snacks.picker.get()[1]
    return picker and picker.list.win:win_valid()
  end)
  return picker
end
local function loaded(picker)
  wait_for(function() return preview_title(picker) ~= '' and
    not preview_title(picker):find('Loading', 1, true) end)
end
local function close_picker(picker)
  picker:close()
  wait_for(function() return sidebar_open() and windows() == 2 end)
end
local function capture_browser(lookup, remote)
  local urls, system, spawn = {}, vim.fn.system, vim.system
  vim.ui.open = function(url) table.insert(urls, url) end
  vim.system = function(command, opts, callback)
    if command[1] ~= 'gh' then return spawn(command, opts, callback) end
    assert(command[2] == 'api' and command[3] == '--hostname' and command[4] == 'github.com')
    local sha = assert(command[5]:match('^repos/example/project/commits/(%x+)/pulls%?per_page=1$'))
    callback(lookup(sha))
  end
  vim.fn.system = function(command)
    if type(command) == 'table' and command[1] == 'git' and command[2] == '-C' then
      assert(command[3] == REPO, 'browser resolved the wrong repository')
      if command[4] == 'remote' then
        return 'origin\t' .. (remote or 'git@github.com:example/project.git') .. ' (fetch)\n'
      end
    end
    return system(command)
  end
  return urls
end
local function direct_log()
  M.log()
  local picker
  wait_for(function()
    picker = Snacks.picker.get()[1]
    return picker and picker.list.win:win_valid()
  end)
  assert(picker.opts.source ~= 'git_log', 'log should open details directly')
  return picker
end
local function filter_text(text)
  assert(vim.bo.filetype == 'gitannotate_filter')
  vim.api.nvim_buf_set_lines(0, 0, -1, false, {text})
  vim.api.nvim_exec_autocmds('TextChangedI', {buffer = 0})
end
'''

SNACKS_CASES = {
    'closing Git log in another tab keeps focus in the code tab': r'''
local picker = direct_log()
diff_loaded(picker)
vim.cmd.tabnew()
local code_win = vim.api.nvim_get_current_win()
picker:close()
wait_for(function() return not picker.layout:valid() end)
assert(vim.api.nvim_get_current_win() == code_win)
''',
    'p titles the blamed hunk and f lists all hunks for its file and revision in normal mode': r'''
local dir = vim.fn.tempname()
local function run(args)
  local result = vim.system(args, { cwd = dir, text = true }):wait()
  assert(result.code == 0, result.stderr)
end
vim.fn.mkdir(dir, 'p')
run({'git', 'init', '-q'})
local old_path, new_path = '旧 "name".txt', 'renamed.txt'
local lines = {}
for i = 1, 40 do lines[i] = 'original line ' .. i end
vim.fn.writefile(lines, dir .. '/' .. old_path)
local function snapshot(message)
  run({'git', 'add', '.'})
  run({'git', '-c', 'user.name=Test', '-c', 'user.email=test@example.org',
    '-c', 'commit.gpgsign=false', 'commit', '-qm', message})
end
snapshot('root')
lines[2], lines[30] = 'other committed hunk', 'selected committed hunk'
vim.fn.writefile(lines, dir .. '/' .. old_path)
vim.fn.writefile({'unrelated file'}, dir .. '/other.txt')
snapshot('two hunks')
run({'git', 'mv', old_path, new_path})
for i = 1, 12 do table.insert(lines, 1, 'working insertion') end
lines[50] = 'selected working hunk'
vim.fn.writefile(lines, dir .. '/' .. new_path)
vim.cmd.edit(dir .. '/' .. new_path)
open()
local sidebar = vim.api.nvim_get_current_win()
local function preview(row, title)
  vim.api.nvim_win_set_cursor(sidebar, {row, 0})
  key('p')
  wait_for(function() return windows() == 3 end)
  assert(sidebar_open())
  key('p')
  assert(vim.api.nvim_win_get_config(0).title[1][1] == title)
  local content = table.concat(vim.api.nvim_buf_get_lines(0, 0, -1, false), '\n')
  key('q')
  assert(vim.api.nvim_get_current_win() == sidebar and windows() == 2)
  return content
end
local committed = preview(42, 'two hunks')
assert(committed:find('original line 30', 1, true) and committed:find(lines[42], 1, true), committed)
assert(not committed:find('other committed hunk', 1, true))
local working_title = 'Working Tree · Not committed yet'
local working = preview(50, working_title)
assert(working:find('original line 38', 1, true) and working:find(lines[50], 1, true), working)
assert(not working:find('working insertion', 1, true))
assert(preview(13, 'root'):find('original line 1', 1, true))
vim.api.nvim_win_set_cursor(sidebar, {14, 0})
key(']]')
assert(vim.api.nvim_win_get_cursor(sidebar)[1] == 42 and windows() == 2)
key('p')
wait_for(function() return windows() == 3 end)
local float = assert(vim.iter(vim.api.nvim_list_wins()):find(function(win)
  return vim.api.nvim_win_get_config(win).relative ~= ''
end))
local float_buf = vim.api.nvim_win_get_buf(float)
local function expect_hunk(row, text)
  wait_for(function()
    return table.concat(vim.api.nvim_buf_get_lines(float_buf, 0, -1, false), '\n'):find(text, 1, true)
  end)
  assert(vim.api.nvim_win_get_cursor(sidebar)[1] == row and vim.api.nvim_get_current_win() == sidebar)
  assert(windows() == 3 and vim.api.nvim_win_get_buf(float) == float_buf)
end
key('[[')
vim.api.nvim_exec_autocmds('CursorMoved', {buffer=0})
expect_hunk(14, 'other committed hunk')
local system, release = vim.system, hold_exits()
key(']]')
key('[[')
key(']]')
vim.api.nvim_exec_autocmds('CursorMoved', {buffer=0})
for _ = 1, 3 do release() end
vim.system = system
expect_hunk(42, 'selected committed hunk')
key(']]') -- last hunk
expect_hunk(42, 'selected committed hunk')
vim.cmd('normal! j')
vim.api.nvim_exec_autocmds('CursorMoved', {buffer=0})
assert(windows() == 2)
vim.cmd.cd('/tmp')
local function file_hunks(row, title, first, selected, count, exit_key)
  assert(vim.api.nvim_get_current_win() == sidebar)
  vim.api.nvim_win_set_cursor(sidebar, {row, 0})
  key('f')
  local picker
  wait_for(function()
    picker = Snacks.picker.get()[1]
    return picker and picker:current_win() == 'list' and picker:current()
      and picker:current().diff:find(selected, 1, true)
  end)
  assert(vim.fn.mode() == 'n' and picker.title == title)
  assert(#picker:items() == count and picker:items()[1].diff:find(first, 1, true))
  wait_for(function() return picker.preview.win:text():find(selected, 1, true) end)
  if count > 1 then
    key('k')
    wait_for(function() return picker.preview.win:text():find(first, 1, true) end)
  end
  if exit_key == '<Esc>' then picker:focus('preview') end
  key(exit_key)
  wait_for(function() return vim.api.nvim_get_current_win() == sidebar and windows() == 2 end)
  assert(vim.api.nvim_win_get_cursor(sidebar)[1] == row)
end
file_hunks(42, 'two hunks', 'other committed hunk', 'selected committed hunk', 2, '<Esc>')
file_hunks(50, working_title, 'working insertion', 'selected working hunk', 2, 'q')
file_hunks(13, 'root', 'original line 1', 'original line 40', 1, 'q')
local function jump(row, lhs, expected, previous, pane)
  vim.api.nvim_set_current_win(sidebar)
  vim.api.nvim_win_set_cursor(sidebar, {row, 0})
  key('f')
  local picker
  wait_for(function()
    picker = Snacks.picker.get()[1]
    return picker and picker:current_win() == 'list' and picker:current()
      and picker:current().diff:find(lines[row], 1, true)
  end)
  if previous then key('k') end
  if pane then picker:focus(pane) end
  key(lhs)
  wait_for(function() return windows() == 2 and vim.api.nvim_buf_get_name(0) == dir .. '/' .. new_path end)
  assert(vim.fn.line('.') == expected, ('expected row %d, got %d'):format(expected, vim.fn.line('.')))
end
jump(50, '<CR>', 50)
jump(42, 'o', 14, true)
vim.api.nvim_buf_set_lines(0, 0, 0, false, {'unsaved insertion'})
jump(42, '<CR>', 43, false, 'preview')
jump(50, 'o', 51)
vim.api.nvim_buf_set_lines(0, 42, 43, false, {})
jump(42, 'o', 43)
assert(vim.api.nvim_get_current_line() == 'original line 31')
''',
    'j k n and p move immediately while the real preview worker is busy': r'''
local renderer = require('git_annotate.preview')
local new, session = renderer.new
renderer.new = function(...)
  session = new(...)
  return session
end
local picker = open_picker(git({'log', '-1', '--format=%H', '--', 'README_ZH.md'}))
history_loaded(picker)
diff_loaded(picker)
vim.rpcnotify(session.channel, 'nvim_exec_lua', [[
  local renderer = require('git_annotate.preview')
  local format = renderer._format
  renderer._format = function(...)
    vim.rpcnotify(1, 'nvim_exec_lua', '_G.worker_busy = true', {})
    vim.uv.sleep(200)
    return format(...)
  end
]], {})
picker.preview:show(picker, {force = true})
wait_for(function() return _G.worker_busy end)
local original, commit = picker:current(), selected_commit(picker)
local start = vim.uv.hrtime()
key('j')
assert(picker:current() ~= original)
key('k')
assert(picker:current() == original)
assert((vim.uv.hrtime() - start) / 1e6 < 100, 'j/k waited for formatting')
local history_buf = history_win(picker).buf
local changed = vim.api.nvim_buf_get_changedtick(history_buf)
key('n')
assert(selected_commit(picker) ~= commit)
key('p')
assert(selected_commit(picker) == commit)
assert(vim.api.nvim_buf_get_changedtick(history_buf) == changed, 'n/p rewrote history text')
diff_loaded(picker)
close_picker(picker)
''',
    'a busy formatter never blocks input and skips superseded queued previews': r'''
local picker = direct_log()
diff_loaded(picker)
local renderer = require('git_annotate.preview')
local session = renderer.new()
-- Delay the real formatter in the child, not the UI event loop.
vim.rpcnotify(session.channel, 'nvim_exec_lua', [[
  local renderer = require('git_annotate.preview')
  local format, calls = renderer._format, 0
  renderer._format = function(...)
    calls = calls + 1
    vim.uv.sleep(200)
    format(...)
    vim.rpcnotify(1, 'nvim_exec_lua', '_G.worker_formats = ...', {calls})
  end
]], {})
local ctx = {picker = picker, preview = picker.preview, item = picker:current(), win = picker.preview.win.win}
local header = {'diff --git a/sample.lua b/sample.lua', '--- a/sample.lua', '+++ b/sample.lua', '@@ -1 +1 @@', '-old'}
local finished, selected = {}, 1
local function queue(index)
  selected = index
  local lines = vim.deepcopy(header)
  lines[#lines + 1] = '+local latest = ' .. index
  renderer.render(session, ctx, lines, function() return selected == index end, function(err)
    assert(not err, err)
    finished[#finished + 1] = index
  end)
end
queue(1)
queue(2)
queue(3)
local input_ran = false
vim.defer_fn(function()
  picker.list:move(0)
  input_ran = true
end, 10)
assert(vim.wait(100, function() return input_ran end, 1), 'formatter blocked the UI')
assert(#finished == 0, 'the test worker should still be busy')
wait_for(function() return #finished == 1 and _G.worker_formats == 2 end)
assert(finished[1] == 3 and picker.preview.win:text():find('latest = 3', 1, true))
local channel = session.channel
renderer.close(session)
wait_for(function() return vim.fn.jobwait({channel}, 0)[1] ~= -1 end)
picker:close()
''',
    'canceling a partially applied preview prevents further writes and closes the worker': r'''
local picker = direct_log()
diff_loaded(picker)
local renderer = require('git_annotate.preview')
local session = renderer.new()
local ctx = {picker = picker, preview = picker.preview, item = picker:current(), win = picker.preview.win.win}
local lines = {'diff --git a/sample.lua b/sample.lua', '--- a/sample.lua', '+++ b/sample.lua', '@@ -1 +1,5000 @@', '-old'}
for i = 1, 5000 do lines[#lines + 1] = '+local value = ' .. i end
local apply, interrupted, ticks, finished = renderer._apply, false, 0, false
renderer._apply = function(s, request)
  apply(s, request)
  if s == session and request.buf and vim.b[request.buf].git_annotate_rendering then
    ticks = ticks + 1
    assert(vim.api.nvim_buf_line_count(request.buf) < #lines, 'entire diff applied in one UI slice')
    renderer.cancel(session)
    interrupted = request.buf
  end
end
renderer.render(session, ctx, lines, function() return true end, function() finished = true end)
wait_for(function() return interrupted end)
local changed = vim.api.nvim_buf_get_changedtick(interrupted)
renderer.close(session)
vim.wait(100)
assert(ticks == 1 and not finished)
assert(vim.api.nvim_buf_get_changedtick(interrupted) == changed)
assert(vim.fn.jobwait({session.channel}, 0)[1] ~= -1)
renderer._apply = apply
picker:close()
''',
    'a failed formatter reports the error and the next preview starts a fresh worker': r'''
local renderer = require('git_annotate.preview')
local new, session = renderer.new
renderer.new = function(...)
  session = new(...)
  return session
end
local picker = direct_log()
diff_loaded(picker)
local channel = session.channel
vim.rpcnotify(channel, 'nvim_exec_lua', [[
  require('git_annotate.preview')._format = function() vim.cmd('cq') end
]], {})
picker.preview:show(picker, {force = true})
wait_for(function() return picker.preview.win:text():find('Diff formatter exited:', 1, true) end)
assert(session.closed)
picker.preview:show(picker, {force = true})
diff_loaded(picker)
assert(not session.closed and session.channel ~= channel)
assert(not picker.preview.win:text():match('^Git annotate:'))
picker:close()
''',
    'a formatter transport failure is reported and can recover on the next selection': r'''
local picker = direct_log()
diff_loaded(picker)
local notify = vim.rpcnotify
vim.rpcnotify = function(channel, method, code, args)
  if code:find('._format', 1, true) then error('test closed formatter channel') end
  return notify(channel, method, code, args)
end
picker.preview:show(picker, {force = true})
wait_for(function() return picker.preview.win:text():find('test closed formatter channel', 1, true) end)
vim.rpcnotify = notify
picker.preview:show(picker, {force = true})
diff_loaded(picker)
assert(not picker.preview.win:text():match('^Git annotate:'))
picker:close()
''',
    'rapid commit navigation loads only the final selection and closing cancels the delay': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local system, calls = vim.system, {}
vim.system = function(command, opts, callback)
  if callback then calls[#calls + 1] = vim.deepcopy(command) end
  return system(command, opts, callback)
end
key('n')
local target = selected_commit(picker)
key('n')
key('p')
assert(selected_commit(picker) == target, 'history selection must move immediately')
assert(#calls == 0, 'intermediate selections started Git processes')
assert(picker:current() == nil, 'old files remain actionable during the delay')
diff_loaded(picker)
local metadata, diffs = 0, 0
for _, command in ipairs(calls) do
  if command[2] == 'show' then metadata = metadata + 1 end
  if vim.tbl_contains(command, '--no-ext-diff') then diffs = diffs + 1 end
end
assert(metadata == 1 and diffs == 1, vim.inspect(calls))
assert(preview_title(picker) == git({'show', '--no-patch', '--format=%s', target}))
calls = {}
key('n')
picker:close()
vim.wait(200)
assert(#calls == 0 and #Snacks.picker.get() == 0 and windows() == 1)
''',
    'filter input coalesces changes, Enter flushes immediately and Esc cancels pending text': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local head = selected_commit(picker)
local target = git({'rev-parse', '--short=8', 'HEAD~1'})
local History = require('git_annotate.history')
local original, applied = History.set_filter, {}
History.set_filter = function(self, query, ...)
  applied[#applied + 1] = query
  return original(self, query, ...)
end
key('f')
filter_text(target:sub(1, 2))
filter_text(target:sub(1, 4))
filter_text(target)
assert(#applied == 0 and selected_commit(picker) == head)
wait_for(function() return selected_commit(picker) == target end)
assert(#applied == 1 and applied[1] == target)
assert(vim.bo.filetype == 'gitannotate_filter', 'preview update stole filter focus')
-- Confirm the latest text without waiting for its timer.
filter_text(head)
key('<CR>')
assert(selected_commit(picker) == head)
vim.wait(150)
assert(#applied == 2, 'a canceled input timer applied the query again')
key('f')
filter_text(target)
key('<Esc>')
vim.wait(150)
assert(selected_commit(picker) == head and #applied == 3)
key('f')
filter_text(target)
picker:close()
vim.wait(150)
assert(#applied == 3 and windows() == 1)
''',
    'switching commits and closing the picker terminate in-flight diff processes': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local system, started, killed, exited = vim.system, 0, 0, 0
vim.system = function(command, opts, callback)
  if vim.tbl_contains(command, '--no-ext-diff') then
    started = started + 1
    local process = system({'sleep', '10'}, opts, function(result)
      exited = exited + 1
      callback(result)
    end)
    local kill = process.kill
    process.kill = function(self, signal)
      killed = killed + 1
      return kill(self, signal)
    end
    return process
  end
  return system(command, opts, callback)
end
picker.preview:show(picker, {force = true})
assert(started == 1)
key('n')
assert(killed == 1)
wait_for(function() return started == 2 end)
picker:close()
wait_for(function() return exited == 2 and windows() == 1 end)
assert(killed == 2 and #Snacks.picker.get() == 0)
''',
    'background previews preserve Snacks text, highlights and metadata for ordinary large diffs': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local D = require('snacks.picker.util.diff')
local header = 'diff --git a/sample.lua b/sample.lua\n--- a/sample.lua\n+++ b/sample.lua\n'
local small = header .. '@@ -1 +1 @@\n-old\n+new\n'
local many = header .. '@@ -1 +1,1200 @@\n-old\n' .. string.rep('+local value = 1\n', 1200)
local fragmented = header
for i = 1, 30 do fragmented = fragmented .. '@@ -' .. i .. ' +' .. i .. ' @@\n-old\n+new\n' end
local long = header .. '@@ -1 +1 @@\n-old\n+' .. string.rep('x', 1100) .. '\n'
local bytes = header .. '@@ -1 +1,100 @@\n-old\n' .. string.rep('+' .. string.rep('x', 130) .. '\n', 100)
local system, output = vim.system, small
vim.system = function(command, opts, callback)
  if vim.tbl_contains(command, '--no-ext-diff') then
    return system({'cat'}, vim.tbl_extend('force', opts, {stdin = output}), callback)
  end
  return system(command, opts, callback)
end
local expected_buf = vim.api.nvim_create_buf(false, true)
local expected_ns = vim.api.nvim_create_namespace('expected_diff')
local actual_ns = vim.api.nvim_get_namespaces().git_annotate_preview
local function marks(buf, ns)
  return vim.tbl_map(function(mark)
    mark[4].ns_id = nil
    return {mark[2], mark[3], mark[4]}
  end,
    vim.api.nvim_buf_get_extmarks(buf, ns, 0, -1, {details = true}))
end
for _, patch in ipairs({small, many, small, fragmented, long, bytes}) do
  output = patch
  local lines = vim.split(vim.trim(patch), '\n', {plain = true})
  D.render(expected_buf, expected_ns, lines)
  -- Any call to the synchronous formatter in the UI process is a regression.
  local format = D.format
  D.format = function() error('UI thread formatted a diff') end
  picker.preview:show(picker, {force = true})
  diff_loaded(picker)
  D.format = format
  local actual = picker.preview.win.buf
  assert(vim.deep_equal(vim.api.nvim_buf_get_lines(actual, 0, -1, false),
    vim.api.nvim_buf_get_lines(expected_buf, 0, -1, false)))
  assert(vim.deep_equal(marks(actual, actual_ns), marks(expected_buf, expected_ns)), 'fancy highlights changed')
  assert(vim.deep_equal(vim.b[actual].snacks_meta, vim.b[expected_buf].snacks_meta), 'diff metadata changed')
end
picker:close()
vim.api.nvim_buf_delete(expected_buf, {force = true})
''',
    'only truncated oversized diffs use the plain preview safety path': r'''
local picker = direct_log()
diff_loaded(picker)
local system = vim.system
local output = 'diff --git a/large.lua b/large.lua\n--- a/large.lua\n+++ b/large.lua\n'
  .. '@@ -1 +1,450000 @@\n-old\n' .. string.rep('+new\n', 450000)
vim.system = function(command, opts, callback)
  if vim.tbl_contains(command, '--no-ext-diff') then
    return system({'cat'}, vim.tbl_extend('force', opts, {stdin = output}), callback)
  end
  return system(command, opts, callback)
end
picker.preview:show(picker, {force = true})
diff_loaded(picker)
assert(preview_title(picker):find('[truncated]', 1, true))
assert(picker.preview.win:text():find('diff preview truncated at 2 MiB.', 1, true))
assert(#vim.api.nvim_buf_get_extmarks(picker.preview.win.buf,
  vim.api.nvim_get_namespaces().git_annotate_preview, 0, -1, {}) == 0)
picker:close()
''',
    'log hides tests by default and Ctrl-t toggles across panes, commits and empty results': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local function check_files(ref, show_tests)
  local expected = vim.split(git({'diff', '--name-only', ref .. '^', ref}), '\n')
  if not show_tests then
    expected = vim.tbl_filter(function(file)
      return not ('/' .. file .. '/'):find('/tests/', 1, true)
    end, expected)
  end
  table.sort(expected)
  wait_for(function()
    if picker:is_active() then return false end
    local actual = vim.tbl_map(function(item) return item.file end, picker:items())
    table.sort(actual)
    return vim.deep_equal(actual, expected)
  end)
end
check_files('HEAD', false)
for _, pane in ipairs({'list', 'input', 'preview'}) do
  picker:focus(pane)
  vim.cmd.stopinsert()
  key('<C-T>')
  check_files('HEAD', true)
  key('<C-T>')
  check_files('HEAD', false)
end
-- The input mapping also supports insert mode.
assert(vim.api.nvim_buf_call(picker.input.win.buf, function()
  return vim.fn.maparg('<C-t>', 'i', false, true).callback
end))
key('<C-T>')
picker:focus('list')
local head = selected_commit(picker)
key('n')
wait_for(function() return selected_commit(picker) ~= head end)
local older = selected_commit(picker)
check_files(older, true)
key('<C-T>')
check_files(older, false)
key('p')
wait_for(function() return selected_commit(picker) == head end)
check_files('HEAD', false)
-- A search matching only hidden tests can recover without clearing the query.
picker.input:set('tests/run.py', '')
picker:find()
wait_for(function() return not picker:is_active() and #picker:items() == 0 end)
key('<C-T>')
wait_for(function()
  return not picker:is_active() and #picker:items() == 1 and picker:current().file == 'tests/run.py'
end)
diff_loaded(picker)
key('<C-T>')
wait_for(function() return not picker:is_active() and #picker:items() == 0 end)
picker:close()
wait_for(function() return windows() == 1 end)
picker = direct_log()
diff_loaded(picker)
check_files('HEAD', false)
picker:close()
''',
    'f filters in place, Enter keeps it, Esc restores it, and clearing shows all commits': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
picker:focus('preview')
local origin, count = vim.api.nvim_get_current_win(), windows()
local target = git({'rev-parse', '--short=8', 'HEAD~1'})
key('f')
assert(vim.bo.filetype == 'gitannotate_filter' and windows() == count + 1)
filter_text(target)
wait_for(function() return selected_commit(picker) == target end)
diff_loaded(picker)
assert(preview_title(picker) == git({'show', '--no-patch', '--format=%s', 'HEAD~1'}))
assert(vim.api.nvim_buf_line_count(history_win(picker).buf) == 2)
key('<CR>')
wait_for(function() return windows() == count and vim.api.nvim_get_current_win() == origin end)
assert(history_win(picker):text():find('Filter: ' .. target, 1, true))
picker:update_titles()
assert(history_win(picker):text():find('Filter: ' .. target, 1, true))
key('f')
assert(vim.api.nvim_get_current_line() == target)
filter_text(git({'rev-parse', '--short=8', 'HEAD'}))
wait_for(function() return selected_commit(picker) ~= target end)
key('<Esc>')
wait_for(function() return windows() == count and selected_commit(picker) == target end)
assert(history_win(picker):text():find('Filter: ' .. target, 1, true))
key('f')
filter_text('')
key('<CR>')
wait_for(function() return windows() == count end)
assert(vim.api.nvim_buf_line_count(history_win(picker).buf) > 1)
assert(not history_win(picker):text():find('Filter:', 1, true))
picker:close()
wait_for(function() return windows() == 1 end)
assert(#Snacks.picker.get() == 0)
''',
    'unmatched filter keeps the diff and closing details cleans the filter window': r'''
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
local text, title = picker.preview.win:text(), preview_title(picker)
key('f')
filter_text('definitely-no-such-commit-[%]')
wait_for(function() return history_win(picker):text():find('No matching commits', 1, true) end)
assert(picker.preview.win:text() == text and preview_title(picker) == title)
local filter_buf = vim.api.nvim_get_current_buf()
picker:close()
wait_for(function() return windows() == 1 end)
assert(not vim.api.nvim_buf_is_valid(filter_buf))
assert(#Snacks.picker.get() == 0)
''',
    'log opens HEAD directly without checkout or blame and restores the source': r'''
local win, buf = vim.api.nvim_get_current_win(), vim.api.nvim_get_current_buf()
local system = vim.system
vim.system = function(command, opts, callback)
  assert(not vim.tbl_contains(command, 'blame'), 'log must not require blame')
  assert(not vim.tbl_contains(command, 'checkout'), 'confirm must not checkout')
  return system(command, opts, callback)
end
vim.cmd.cd('/tmp')
local picker = direct_log()
history_loaded(picker)
diff_loaded(picker)
assert(selected_commit(picker) == git({'rev-parse', '--short=8', 'HEAD'}))
for _, b in ipairs(vim.api.nvim_list_bufs()) do assert(vim.bo[b].filetype ~= 'gitannotate') end
local head = selected_commit(picker)
picker:focus('list')
key('n')
wait_for(function() return selected_commit(picker) ~= head end)
diff_loaded(picker)
key('p')
wait_for(function() return selected_commit(picker) == head end)
diff_loaded(picker)
key('<C-O>')
assert(picker:current_win() == 'preview')
key('<C-O>')
assert(picker:current_win() == 'list')
picker:close()
wait_for(function() return windows() == 1 and vim.api.nvim_get_current_win() == win end)
assert(vim.api.nvim_get_current_buf() == buf and vim.fn.getcwd() == '/tmp')
''',
    'standalone log uses cwd for unnamed and special buffers': r'''
for _, special in ipairs({false, true}) do
  vim.cmd.enew()
  if special then
    vim.api.nvim_buf_set_name(0, 'test://dashboard')
    vim.bo.buftype = 'nofile'
  end
  local buf = vim.api.nvim_get_current_buf()
  local picker = direct_log()
  history_loaded(picker)
  diff_loaded(picker)
  assert(selected_commit(picker) == git({'rev-parse', '--short=8', 'HEAD'}))
  picker:close()
  wait_for(function() return windows() == 1 and vim.api.nvim_get_current_buf() == buf end)
end
''',
    'detail Enter and o open the selected working tree file at its first change': r'''
vim.cmd.cd('/tmp')
for _, entry in ipairs({{'list', '<CR>'}, {'preview', 'o'}}) do
  vim.cmd.edit(REPO .. '/README.md')
  local picker = direct_log()
  diff_loaded(picker)
  local file = picker:current().file
  local patch = git({'diff', '--unified=0', 'HEAD^', 'HEAD', '--', file})
  local expected = assert(tonumber(patch:match('@@ %-%d+,?%d* %+(%d+)')))
  picker:focus(entry[1])
  key(entry[2])
  wait_for(function() return windows() == 1 end)
  assert(vim.api.nvim_buf_get_name(0) == REPO .. '/' .. file)
  assert(vim.api.nvim_win_get_cursor(0)[1] == expected)
  assert(#Snacks.picker.get() == 0)
end
''',
    'first hunk navigation handles context, deletions, missing hunks and current file bounds': r'''
local header = 'diff --git a/README_ZH.md b/README_ZH.md\n--- a/README_ZH.md\n+++ b/README_ZH.md\n'
local cases = {
  {header .. '@@ -6,4 +6,4 @@\n context\n context\n-old\n+new\n context\n', 8},
  {header .. '@@ -6,3 +6,2 @@\n context\n-deleted\n context\n', 7},
  {header .. '@@ -6 +5,0 @@\n-deleted\n', 6},
  {header .. '@@ -999999 +999999 @@\n-old\n+new\n', 'last'},
  {'diff --git a/old.md b/README_ZH.md\nsimilarity index 100%\nrename from old.md\nrename to README_ZH.md\n'},
  {'diff --git a/README_ZH.md b/README_ZH.md\nBinary files differ\n'},
  {nil}, -- A failed diff query must still open the file.
}
for _, case in ipairs(cases) do
  vim.cmd.edit(REPO .. '/README.md')
  local picker = direct_log()
  diff_loaded(picker)
  local file = picker:current().file
  local system = vim.system
  vim.system = function(command, opts, callback)
    if vim.tbl_contains(command, 'diff') then
      command = case[1] and {'printf', '%s', case[1]} or {'git', '--invalid-hunk-test-option'}
    end
    return system(command, opts, callback)
  end
  key('<CR>')
  wait_for(function() return windows() == 1 end)
  vim.system = system
  assert(vim.api.nvim_buf_get_name(0) == REPO .. '/' .. file)
  local expected = case[2] == 'last' and vim.api.nvim_buf_line_count(0) or case[2]
  if expected then assert(vim.api.nvim_win_get_cursor(0)[1] == expected) end
end
''',
    'closing the picker cancels a pending first hunk confirmation': r'''
local main, buf = vim.api.nvim_get_current_win(), vim.api.nvim_get_current_buf()
local picker = direct_log()
diff_loaded(picker)
local release = hold_exits()
key('<CR>')
assert(not picker.closed)
picker:close()
wait_for(function() return windows() == 1 end)
local cursor = vim.api.nvim_win_get_cursor(main)
release()
assert(vim.api.nvim_get_current_buf() == buf)
assert(vim.deep_equal(vim.api.nvim_win_get_cursor(main), cursor))
assert(#Snacks.picker.get() == 0)
''',
    'missing working tree file reports its path and keeps the details open': r'''
local picker = direct_log()
diff_loaded(picker)
local item = picker:current()
local original = item.file
local missing = vim.fn.tempname() .. ' deleted file.txt'
item.file = missing
picker:focus('preview')
key('<CR>')
assert(not picker.closed and picker:current_win() == 'preview')
assert(notices[#notices]:find('file no longer exists: ' .. missing, 1, true))
assert(vim.fn.bufnr(missing) == -1, 'missing file must not create a buffer')
item.file = original
picker:close()
''',
    'log ignores repository lookup results after buffer replacement': r'''
local release = hold_exits()
M.log()
M.log()
release() -- Superseded repository lookup.
assert(#Snacks.picker.get() == 0)
vim.cmd.enew()
release() -- Latest lookup must not open a picker in the replacement buffer.
assert(#Snacks.picker.get() == 0 and windows() == 1)
''',
    'log cannot open details after the source buffer changes during file loading': r'''
local release = hold_exits()
M.log()
release() -- Resolve HEAD; start parent lookup.
vim.cmd.enew()
release() -- Parent lookup starts the changed-file query.
release() -- Ignore the stale file list.
assert(#Snacks.picker.get() == 0 and windows() == 1)
''',
    'cwd-scoped log starts at the newest cwd commit and lists only commits touching cwd': r'''
local dir = 'lua/git_annotate'
local expected = vim.split(git({'log', '--all', '--format=%h', 'HEAD', '--', dir}), '\n')
local newest = git({'log', '-1', '--format=%H', 'HEAD', '--', dir}):sub(1, 8)
vim.cmd.cd(REPO .. '/' .. dir)
M.log({scope = 'cwd'})
local picker
wait_for(function()
  picker = Snacks.picker.get()[1]
  return picker and picker.list.win:win_valid()
end)
history_loaded(picker)
assert(selected_commit(picker) == newest)
local win = history_win(picker)
wait_for(function()
  return #vim.tbl_filter(function(line) return line:match('%x%x%x%x%x%x%x') end,
    vim.api.nvim_buf_get_lines(win.buf, 0, -1, false)) == #expected
end)
for _, line in ipairs(vim.api.nvim_buf_get_lines(win.buf, 0, -1, false)) do
  local sha = line:match(' (%x%x%x%x%x%x%x+) ')
  assert(not sha or vim.tbl_contains(expected, sha), line)
end
picker:close()
''',
    'standalone log reports Git errors without opening a picker': r'''
vim.cmd.enew()
vim.cmd.cd('/tmp')
vim.notify = function(msg) table.insert(notices, msg) end
M.log()
wait_for(function() return #notices > 0 end)
assert(notices[#notices]:find('not a git repository', 1, true))
assert(#Snacks.picker.get() == 0 and windows() == 1)
''',
    'O browses the sidebar line commit from the source repository and rejects uncommitted lines': r'''
local older, head = git({'rev-parse', 'HEAD~1'}), git({'rev-parse', 'HEAD'})
local pr = 'https://github.com/example/project/pull/11'
local urls = capture_browser(function(sha)
  return {code = 0, stdout = sha == older and pr .. '\n' or ''}
end)
M._open_sidebar({
  {sha = older, text = 'Older commit', author_time = os.time()},
  {sha = head, text = 'Head commit', author_time = os.time()},
  {sha = string.rep('0', 40), text = 'Uncommitted', author_time = 0, uncommitted = true},
}, vim.api.nvim_get_current_buf(), vim.api.nvim_get_current_win(), 1, 1, REPO)
vim.cmd.cd('/tmp')
local cwd = vim.fn.getcwd()
local sidebar = vim.api.nvim_get_current_win()
for row, sha in ipairs({older, head}) do
  vim.api.nvim_win_set_cursor(sidebar, {row, 0})
  key('O')
  wait_for(function() return urls[row] end)
  assert(urls[row] == (row == 1 and pr or 'https://github.com/example/project/commit/' .. sha))
  assert(vim.api.nvim_get_current_win() == sidebar and sidebar_open())
end
vim.api.nvim_win_set_cursor(sidebar, {3, 0})
key('O')
assert(#urls == 2 and notices[#notices]:find('uncommitted changes', 1, true))
assert(vim.fn.getcwd() == cwd, vim.fn.getcwd())
''',
    'O falls back when gh fails to run or GitHub returns an error': r'''
open()
local calls = 0
local urls = capture_browser(function()
  calls = calls + 1
  if calls == 1 then error('ENOENT') end
  return {code = 1, stderr = 'HTTP 403'}
end)
for i = 1, 2 do
  key('O')
  wait_for(function() return urls[i] end)
  assert(urls[i]:match('^https://github%.com/example/project/commit/%x+$'))
end
assert(calls == 2)
''',
    'O opens non-GitHub remotes without a PR lookup': r'''
open()
local calls = 0
local urls = capture_browser(function() calls = calls + 1 end, 'git@gitlab.com:example/project.git')
key('O')
assert(calls == 0 and urls[1]:match('^https://gitlab%.com/example/project/%-/commit/%x+$'))
''',
    'O in picker panes follows the selected history commit and preserves the picker': r'''
local initial_sha
local pr = 'https://github.com/example/project/pull/11'
local urls = capture_browser(function(sha)
  return {code = 0, stdout = sha == initial_sha and pr or ''}
end)
local picker = open_picker(string.rep('0', 40))
history_loaded(picker)
key('O')
assert(#urls == 0 and notices[#notices]:find('uncommitted changes', 1, true))
key('n')
diff_loaded(picker)
local initial = selected_commit(picker)
initial_sha = git({'rev-parse', initial})
vim.cmd.cd('/tmp')
local cwd = vim.fn.getcwd()
for i, pane in ipairs({'list', 'input', 'preview'}) do
  picker:focus(pane)
  vim.cmd.stopinsert()
  key('O')
  wait_for(function() return urls[i] end)
  assert(urls[i] == pr)
  assert(not picker.closed and picker:current_win() == pane)
end
assert(vim.fn.getcwd() == cwd, vim.fn.getcwd())
picker:focus('list')
key('n')
wait_for(function() return selected_commit(picker) ~= initial end)
diff_loaded(picker)
key('O')
wait_for(function() return urls[4] end)
assert(urls[4] == 'https://github.com/example/project/commit/' .. git({'rev-parse', selected_commit(picker)}))
close_picker(picker)
''',
    'diff loading waits three seconds and ignores completed, superseded and closed previews': r'''
local picker = open_picker(git({'log', '-1', '--format=%H', '--', 'README_ZH.md'}))
history_loaded(picker)
diff_loaded(picker)
local system, defer = vim.system, vim.defer_fn
local releases, timers = {}, {}
vim.system = function(command, opts, callback)
  if command[3] == 'diff' and vim.tbl_contains(command, '--no-ext-diff') then
    return system(command, opts, function(result)
      vim.schedule(function()
        table.insert(releases, function(fail)
          if fail then result.code, result.stderr = 128, 'test diff failure' end
          callback(result)
        end)
      end)
    end)
  end
  return system(command, opts, callback)
end
-- Advance only the loading timers explicitly, without making the suite sleep.
vim.defer_fn = function(callback, ms)
  if ms == 3000 then
    table.insert(timers, callback)
    return
  end
  return defer(callback, ms)
end
local function start_preview()
  local count = #releases
  picker.preview:show(picker, {force = true})
  wait_for(function() return #releases > count end)
  assert(#timers == #releases, 'loading threshold must be 3000 ms')
  assert(not picker.preview.win:text():find('Loading diff', 1, true))
  return #releases
end
local function finish(index, fail)
  releases[index](fail)
  wait_for(function() return picker.preview.win:text() ~= '' and
    not picker.preview.win:text():find('Loading diff', 1, true) end)
  local content = picker.preview.win:text()
  timers[index]()
  assert(picker.preview.win:text() == content, 'completed request showed loading')
  return content
end

local fast = start_preview()
finish(fast)
local slow = start_preview()
timers[slow]()
assert(picker.preview.win:text() == 'Loading diff…')
finish(slow)

-- Navigate away and back to the same item while its first diff is pending.
local original = picker:current()
local stale = start_preview()
picker.list:move(1)
assert(picker:current() ~= original)
local away = start_preview()
picker.list:move(-1)
assert(picker:current() == original)
local current = start_preview()
timers[stale]()
timers[away]()
assert(picker.preview.win:text() == '', 'obsolete request showed loading')
releases[stale]()
releases[away]()
vim.wait(50)
assert(picker.preview.win:text() == '', 'obsolete result replaced current preview')
finish(current)

local failed = start_preview()
assert(finish(failed, true):find('Git annotate:', 1, true))
local closed = start_preview()
close_picker(picker)
local buffers = #vim.api.nvim_list_bufs()
timers[closed]()
releases[closed]()
vim.wait(50)
assert(windows() == 2 and #vim.api.nvim_list_bufs() == buffers)
''',
    'history locates and highlights the initial commit below changed files': r'''
local sha = git({'rev-parse', 'HEAD~2'})
local picker = open_picker(sha)
history_loaded(picker)
assert(selected_commit(picker) == sha:sub(1, 8))
local win = history_win(picker)
local row = vim.api.nvim_win_get_cursor(win.win)[1]
local marks = vim.api.nvim_buf_get_extmarks(win.buf, -1,
  {row - 1, 0}, {row - 1, -1}, {details = true})
local groups, selected = {}, false
for _, mark in ipairs(marks) do
  groups[mark[4].hl_group or ''] = true
  selected = selected or mark[4].line_hl_group == 'Visual'
end
assert(selected and groups.DiagnosticInfo)
assert(groups.SnacksPickerGitCommit and groups.SnacksPickerGitDate and groups.SnacksPickerGitAuthor)
assert(win:text():find('▶ ' .. picker.opts.icons.git.commit .. git({'rev-parse', '--short', sha}), 1, true))
local hp = vim.api.nvim_win_get_position(win.win)
local lp = vim.api.nvim_win_get_position(picker.list.win.win)
assert(hp[1] > lp[1] and hp[2] + 1 == lp[2])
assert(win:text():find(git({'rev-parse', '--short', 'HEAD'}), 1, true))
local expected = vim.split(git({'log', '--all', '--date-order', '--format=%H', 'HEAD', sha, '--'}), '\n')
local displayed = vim.api.nvim_buf_get_lines(win.buf, 0, -1, false)
assert(#displayed == #expected)
for i, commit in ipairs(expected) do
  assert(displayed[i]:find(git({'rev-parse', '--short', commit}), 1, true))
end
-- Match the default Snacks Git log columns and formatting, including author and human date.
local fields = vim.split(git({'show', '--no-patch', '--format=%h%x00%ch%x00%s%x00%an', sha}), '\0')
local expected_line = Snacks.picker.highlight.to_text(Snacks.picker.format.git_log({
  commit = fields[1], date = fields[2], msg = fields[3], author = fields[4],
}, picker))
assert(displayed[row] == '▶ ' .. expected_line)
local buf = win.buf
vim.o.columns, vim.o.lines = 80, 28
vim.api.nvim_exec_autocmds('VimResized', {})
vim.wait(150)
win = history_win(picker)
assert(selected_commit(picker) == sha:sub(1, 8))
local pos = vim.api.nvim_win_get_position(win.win)
assert(pos[1] + vim.api.nvim_win_get_height(win.win) < vim.o.lines)
assert(pos[2] + vim.api.nvim_win_get_width(win.win) < vim.o.columns)
close_picker(picker)
assert(not vim.api.nvim_buf_is_valid(buf))
''',
    'p and n update the selected commit, changed files, diff title and K details': r'''
vim.cmd.edit(REPO .. '/lua/git_annotate.lua')
local picker = open_picker()
history_loaded(picker)
local commits = vim.split(git({'log', '--all', '--date-order', '--format=%H', 'HEAD', '--'}), '\n')
local index
for i, sha in ipairs(commits) do if sha == git({'rev-parse', 'HEAD'}) then index = i end end
local older = commits[index + 1]
local subject = git({'show', '--no-patch', '--format=%s', older})
key('n')
local title = expected_files_title(older)
wait_for(function() return picker.title == title end)
diff_loaded(picker)
assert(selected_commit(picker) == older:sub(1, 8))
assert(history_win(picker):text():find('▶ ' .. picker.opts.icons.git.commit .. git({'rev-parse', '--short', commits[index]}), 1, true))
assert(not history_win(picker):text():find('▶ ' .. picker.opts.icons.git.commit .. git({'rev-parse', '--short', older}), 1, true))
assert(preview_title(picker) == subject)
local expected = vim.split(git({'diff', '--name-only', older .. '^', older}), '\n')
expected = vim.tbl_filter(function(file)
  return not ('/' .. file .. '/'):find('/tests/', 1, true)
end, expected)
local files = vim.tbl_map(function(item) return item.file end, picker:items())
table.sort(expected)
table.sort(files)
assert(vim.deep_equal(files, expected), vim.inspect(files))
assert(picker:current().file == 'lua/git_annotate.lua')
key('K')
wait_for(function() return vim.api.nvim_buf_get_lines(0, 0, -1, false)[1]:find(older:sub(1, 7), 1, true) end)
assert(vim.api.nvim_buf_get_lines(0, 0, -1, false)[5] == subject)
key('q')
picker:focus('preview')
assert(vim.fn.maparg('p', 'n') == '')
vim.api.nvim_win_set_cursor(0, {1, 0})
local next_line = vim.fn.search('^.', 'nW')
assert(next_line > 1)
vim.fn.setreg('/', '^.')
vim.cmd('silent normal n')
assert(vim.api.nvim_win_get_cursor(0)[1] == next_line)
assert(selected_commit(picker) == older:sub(1, 8))
picker:focus('input')
vim.cmd.stopinsert()
key('p')
diff_loaded(picker)
assert(selected_commit(picker) == commits[index]:sub(1, 8))
assert(preview_title(picker) == git({'show', '--no-patch', '--format=%s', 'HEAD'}))
close_picker(picker)
''',
    'root commit is reachable and moving past the oldest entry is a no-op': r'''
local root = git({'rev-list', '--max-parents=0', 'HEAD'}):match('%S+')
local picker = open_picker(root)
history_loaded(picker)
diff_loaded(picker)
local text = picker.preview.win:text()
key('n')
vim.wait(50)
assert(selected_commit(picker) == root:sub(1, 8) and picker.preview.win:text() == text)
key('p')
diff_loaded(picker)
assert(selected_commit(picker) ~= root:sub(1, 8))
close_picker(picker)
''',
    'working tree remains available after browsing repository commits': r'''
local picker = open_picker(string.rep('0', 40))
history_loaded(picker)
key('n')
wait_for(function() return selected_commit(picker) end)
diff_loaded(picker)
assert(selected_commit(picker))
key('p')
diff_loaded(picker)
assert(history_win(picker):text():find('▶ Working Tree', 1, true))
local lines = vim.api.nvim_buf_get_lines(history_win(picker).buf, 0, -1, false)
assert(lines[1] == '▶ Working Tree · Not committed yet')
assert(preview_title(picker) == 'Working Tree · Not committed yet')
key('K')
assert(vim.api.nvim_buf_get_lines(0, 0, -1, false)[2] == 'Not committed yet')
key('q')
close_picker(picker)
''',
    'rapid history navigation ignores obsolete file lists, metadata and diff callbacks': r'''
local picker = open_picker()
history_loaded(picker)
diff_loaded(picker)
local title = preview_title(picker)
local system, releases = vim.system, {}
vim.system = function(command, opts, callback)
  return system(command, opts, callback and function(result)
    vim.schedule(function() table.insert(releases, function() callback(result) end) end)
  end)
end
key('n')
wait_for(function() return #releases >= 2 end)
key('p')
-- Release newer requests first, then all results from the older selection.
wait_for(function() return #releases >= 4 end)
for _ = 1, 10 do
  while #releases > 0 do table.remove(releases)() end
  vim.wait(40)
end
diff_loaded(picker)
assert(selected_commit(picker) == git({'rev-parse', '--short=8', 'HEAD'}))
assert(preview_title(picker) == title)
key('K')
assert(vim.api.nvim_buf_get_lines(0, 0, -1, false)[5] == title)
key('q')
close_picker(picker)
''',
    'late per-file diff cannot overwrite a newer history selection': r'''
local picker = open_picker()
history_loaded(picker)
diff_loaded(picker)
local subject = preview_title(picker)
local system, release = vim.system
local hold_diff = true
vim.system = function(command, opts, callback)
  if hold_diff and command[3] == 'diff' and vim.tbl_contains(command, '--no-ext-diff') then
    return system(command, opts, function(result) release = function() callback(result) end end)
  end
  return system(command, opts, callback)
end
key('n')
wait_for(function() return release ~= nil end)
hold_diff = false
key('p')
diff_loaded(picker)
local content = picker.preview.win:text()
release()
vim.wait(100)
assert(preview_title(picker) == subject and picker.preview.win:text() == content)
close_picker(picker)
''',
    'an empty commit file list still allows history navigation': r'''
local system = vim.system
local empty_files = true
vim.system = function(command, opts, callback)
  if empty_files and vim.tbl_contains(command, '--name-status') then
    command = {'git', 'diff', '--name-status', '-z', 'HEAD', 'HEAD'}
  end
  return system(command, opts, callback)
end
local picker = open_picker()
history_loaded(picker)
assert(picker.list:count() == 0 and not picker.closed)
empty_files = false
key('n')
diff_loaded(picker)
assert(picker.list:count() > 0)
close_picker(picker)
''',
    'commit info and diff can finish independently without overwriting the subject': r'''
local system, releases = vim.system, {}
vim.system = function(command, opts, callback)
  local kind
  if command[2] == 'show' and command[4] and command[4]:find('--format=commit', 1, true) then
    kind = 'info'
  elseif (command[3] == 'diff' and vim.tbl_contains(command, '--no-ext-diff')) or
    (command[3] == 'diff-tree' and vim.tbl_contains(command, '-p')) then
    kind = 'diff'
  end
  if kind then
    return system(command, opts, function(result)
      releases[kind] = function() callback(result) end
    end)
  end
  return system(command, opts, callback)
end
local picker = open_picker()
wait_for(function() return releases.info and releases.diff end)
key('K')
local info_buf = vim.api.nvim_get_current_buf()
assert(vim.api.nvim_buf_get_lines(info_buf, 0, -1, false)[1] == 'Loading commit info…')
releases.info()
loaded(picker)
local subject = git({'show', '--no-patch', '--format=%s', 'HEAD'})
assert(preview_title(picker) == subject)
assert(picker.title == expected_files_title('HEAD'))
assert(vim.api.nvim_buf_get_lines(info_buf, 0, -1, false)[5] == subject)
key('q')
releases.diff()
diff_loaded(picker)
assert(preview_title(picker) == subject)
close_picker(picker)
''',
    'commit subject is the preview title across file changes, scrolling and resize': r'''
local picker = open_picker()
loaded(picker)
local subject = git({'show', '--no-patch', '--format=%s', 'HEAD'})
assert(preview_title(picker) == subject)
for _, win in pairs(picker.layout.box_wins) do
  assert(not win.opts.text, 'unexpected commit info pane')
end
diff_loaded(picker)
if picker.list:count() > 1 then
  local previous = picker:current()
  picker.list:move(1)
  picker:show_preview()
  wait_for(function() return picker.preview.item == picker:current() end)
  assert(picker:current() ~= previous)
end
picker:focus('preview')
vim.cmd('normal! G')
assert(preview_title(picker) == subject)
for _, size in ipairs({{80, 28}, {160, 50}}) do
  vim.o.columns, vim.o.lines = size[1], size[2]
  vim.api.nvim_exec_autocmds('VimResized', {})
  vim.wait(150)
  assert(preview_title(picker) == subject)
  local title = vim.api.nvim_win_get_config(picker.preview.win.win).title
  assert(table.concat(vim.tbl_map(function(chunk) return chunk[1] end, title)):find(subject, 1, true))
  local lp = vim.api.nvim_win_get_position(picker.list.win.win)
  local pp = vim.api.nvim_win_get_position(picker.preview.win.win)
  if size[1] < 100 then assert(pp[1] > lp[1]) else assert(pp[2] > lp[2]) end
  for _, win in ipairs({picker.list.win, picker.preview.win}) do
    local p = vim.api.nvim_win_get_position(win.win)
    assert(p[1] + vim.api.nvim_win_get_height(win.win) < vim.o.lines)
    assert(p[2] + vim.api.nvim_win_get_width(win.win) < vim.o.columns)
  end
end
close_picker(picker)
''',
    'long commit info is cached, scrollable and returns to the originating pane': r'''
local system, calls = vim.system, 0
vim.system = function(command, opts, callback)
  if command[2] == 'show' and command[4] and command[4]:find('--format=commit', 1, true) then
    calls = calls + 1
    command = vim.deepcopy(command)
    for i = 1, 60 do command[4] = command[4] .. '%n正文 body ' .. i end
  end
  return system(command, opts, callback)
end
local picker = open_picker()
loaded(picker)
assert(preview_title(picker) == git({'show', '--no-patch', '--format=%s', 'HEAD'}))
assert(not picker.preview.win:text():find('正文 body', 1, true))
for _, pane in ipairs({'list', 'input'}) do
  picker:focus(pane)
  local item = picker:current()
  key('<C-O>')
  assert(picker:current_win() == 'preview')
  key('<C-O>')
  assert(picker:current_win() == pane and picker:current() == item)
end
for _, pane in ipairs({'list', 'preview'}) do
  picker:focus(pane)
  local origin = vim.api.nvim_get_current_win()
  key('K')
  assert(vim.bo.filetype == 'git' and not vim.bo.modifiable and vim.wo.wrap)
  assert(table.concat(vim.api.nvim_buf_get_lines(0, 0, -1, false), '\n'):find('正文 body 60', 1, true))
  local buf = vim.api.nvim_get_current_buf()
  vim.cmd('normal! G')
  assert(vim.api.nvim_win_get_cursor(0)[1] > 50)
  key('<Esc>')
  assert(vim.api.nvim_get_current_win() == origin and not picker.closed)
  assert(not vim.api.nvim_buf_is_valid(buf))
end
assert(calls == 1)
key('K')
local detail = vim.api.nvim_get_current_buf()
close_picker(picker)
assert(not vim.api.nvim_buf_is_valid(detail))
''',
    'working tree title does not request commit metadata': r'''
local system, calls = vim.system, 0
vim.system = function(command, opts, callback)
  if command[2] == 'show' then calls = calls + 1 end
  return system(command, opts, callback)
end
local picker = open_picker(string.rep('0', 40))
loaded(picker)
assert(preview_title(picker) == 'Working Tree · Not committed yet')
key('K')
assert(vim.api.nvim_buf_get_lines(0, 0, -1, false)[2] == 'Not committed yet')
key('q')
assert(calls == 0)
close_picker(picker)
''',
    'late commit metadata cannot recreate a closed picker': r'''
local system, release = vim.system
vim.system = function(command, opts, callback)
  if command[2] == 'show' and command[4] and command[4]:find('--format=commit', 1, true) then
    return system(command, opts, function(result)
      release = function() callback(result) end
    end)
  end
  return system(command, opts, callback)
end
local picker = open_picker()
wait_for(function() return release ~= nil end)
assert(preview_title(picker):find('Loading', 1, true))
close_picker(picker)
local buffers = #vim.api.nvim_list_bufs()
release()
vim.wait(100)
assert(sidebar_open() and windows() == 2 and #vim.api.nvim_list_bufs() == buffers)
''',
    'metadata failure is shown without blocking diff preview': r'''
local system = vim.system
vim.system = function(command, opts, callback)
  if command[2] == 'show' and command[4] and command[4]:find('--format=commit', 1, true) then
    command = {'git', 'show', '--invalid-git-annotate-test-option'}
  end
  return system(command, opts, callback)
end
local picker = open_picker()
loaded(picker)
assert(preview_title(picker) == 'Commit info unavailable · K: details')
key('K')
assert(vim.api.nvim_buf_get_lines(0, 0, -1, false)[1]:find('Git annotate:', 1, true))
key('q')
diff_loaded(picker)
assert(picker.preview.win:text() ~= '')
close_picker(picker)
''',
    'root commit shows metadata and Ctrl-o focuses its per-file preview': r'''
local root = git({'rev-list', '--max-parents=0', 'HEAD'}):match('%S+')
local picker = open_picker(root)
loaded(picker)
assert(preview_title(picker) == git({'show', '--no-patch', '--format=%s', root}))
diff_loaded(picker)
local count = windows()
local content = picker.preview.win:text()
key('<C-O>')
assert(not picker.closed and picker:current_win() == 'preview')
assert(windows() == count and picker.preview.win:text() == content)
close_picker(picker)
''',
}


SNACKS_CASES['history rendering stays bounded while selection crosses window edges and resizes'] = HISTORY_PREAMBLE + r'''
local history = history_at(9000)
local formatted = 0
history.opts.format = function(item)
  formatted = formatted + 1
  return {{item.commit .. ' ' .. item.subject, 'Comment'}}
end
local win = Snacks.win({width=80,height=10,bo={modifiable=false},show=true})
history:load()
records(requests[1],1,10000)
requests[1].on_exit()
history:render(win)
assert(history.index==9000 and formatted<=30)
assert(vim.api.nvim_buf_line_count(win.buf)<=30)
local function check_selection()
  local row=vim.api.nvim_win_get_cursor(win.win)[1]
  assert(win:lines(row,row)[1]:find(string.format('%08x',history.index),1,true))
  assert(vim.api.nvim_buf_line_count(win.buf)<=3*vim.api.nvim_win_get_height(win.win)+2)
end
check_selection()
local changed=vim.api.nvim_buf_get_changedtick(win.buf)
history:move(1)
history:move(-1)
assert(vim.api.nvim_buf_get_changedtick(win.buf)==changed,'ordinary navigation rewrote the history')
for _=1,80 do history:move(1);check_selection() end
for _=1,120 do history:move(-1);check_selection() end
assert(history.index==8960)
local before=formatted
records(requests[1],10001,11000)
history:render()
assert(formatted==before,'appending off-screen history reformatted visible rows')
win.opts.height=5
win:update()
history:render()
check_selection()
history:set_filter('alice [x]')
wait_for(function() return not history.filter_next end)
history:render()
assert(#history.visible==2 and history.index==205)
check_selection()
history:move(1)
assert(history.index==407)
check_selection()
history:set_filter('',9000)
wait_for(function() return not history.filter_next end)
history:render()
check_selection()
assert(history.index==9000 and #history.visible==11000)
history:close()
win:close()
'''


SNACKS_CASES['P and N select the newest and oldest history commits'] = r'''
local commits = vim.split(git({'log', '--all', '--date-order', '--format=%H', 'HEAD'}), '\n')
local picker = open_picker(git({'rev-parse', 'HEAD~1'}))
history_loaded(picker)
key('N')
wait_for(function() return selected_commit(picker) == commits[#commits]:sub(1, 8) end)
key('P')
wait_for(function() return selected_commit(picker) == commits[1]:sub(1, 8) end)
close_picker(picker)
'''

SNACKS_CASES['Snacks resume restores history display and navigation after closing the picker'] = r'''
local picker=open_picker()
history_loaded(picker)
key('n')
diff_loaded(picker)
local selected=selected_commit(picker)
close_picker(picker)
picker=Snacks.picker.resume()
history_loaded(picker)
assert(selected_commit(picker)==selected)
key('p')
assert(selected_commit(picker)~=selected)
close_picker(picker)
'''


def main():
    failed = 0
    cases = dict(CASES)
    snacks = Path(os.environ.get('SNACKS', '~/.local/share/nvim/lazy/snacks.nvim')).expanduser()
    if (snacks / 'lua/snacks/init.lua').is_file():
        for name, case in SNACKS_CASES.items():
            cases[name] = 'local SNACKS = ' + json.dumps(str(snacks)) + '\n' + SNACKS_PREAMBLE + case
    else:
        print('SKIP: Snacks integration tests (set SNACKS to your snacks.nvim directory)')
    with tempfile.TemporaryDirectory(prefix='git-annotate-tests-') as temp:
        for index, (name, case) in enumerate(cases.items()):
            script = Path(temp) / f'case_{index}.lua'
            script.write_text(
                'local REPO = ' + json.dumps(str(REPO)) + '\n'
                + PREAMBLE + '\n' + case + '\nvim.cmd("qa!")\n'
            )
            result = subprocess.run(
                [os.environ.get('NVIM', 'nvim'), '--headless', '-u', 'NONE', '-l', str(script)],
                cwd=REPO, capture_output=True, text=True, timeout=15,
            )
            # Scheduled Lua errors can be reported without a nonzero process exit.
            output = result.stdout + result.stderr
            passed = result.returncode == 0 and 'Error' not in output and 'stack traceback' not in output
            print(('PASS' if passed else 'FAIL') + ': ' + name)
            if not passed:
                failed += 1
                print(output)
    print(f'{len(cases) - failed}/{len(cases)} passed')
    raise SystemExit(bool(failed))


if __name__ == '__main__':
    main()
