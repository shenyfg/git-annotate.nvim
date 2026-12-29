local M = {}

local MAX_DIFF_PREVIEW_BYTES = 2 * 1024 * 1024
local DIFF_LOADING_DELAY_MS = 3000
local DETAIL_DELAY_MS = 40
local FILTER_DELAY_MS = 100
local WORKING_TREE_TITLE = "Working Tree · Not committed yet"
local pending_request
local log_request = 0
local hover_requests = {}

-- Git C-quotes paths containing control characters, quotes or non-ASCII bytes.
local function blame_path(path)
	if path:sub(1, 1) ~= '"' then
		return path
	end
	local escapes = { a = "\a", b = "\b", t = "\t", n = "\n", v = "\v", f = "\f", r = "\r" }
	return (path:sub(2, -2):gsub("\\([0-7]?[0-7]?.)", function(char)
		local byte = tonumber(char, 8)
		return byte and string.char(byte) or escapes[char] or char
	end))
end

--- 解析 git blame --line-porcelain 输出
--- 每个 commit 块格式：
---   <sha> <orig_line> <final_line> [<num_lines>]
---   author <name>
---   author-mail <email>
---   author-time <unix_ts>
---   author-tz <tz>
---   committer ...
---   summary <msg>
---   filename <path>   ← 块的最后一行
---   \t<line_content>  ← 实际代码行
--- @param blame_output string[]
--- @return {text: string, author_time: integer, sha: string}[]
local function parse_blame(blame_output)
	local annotations = {}
	local current = {}

	for _, line in ipairs(blame_output) do
		local sha, orig_line = line:match("^(%x+) (%d+) %d+")
		if sha then
			current.sha = sha
			current.orig_line = tonumber(orig_line)
		end
		local parent, old_path = line:match("^previous (%x+) (.+)$")
		if parent then
			current.parent_blob = parent .. ":" .. blame_path(old_path)
		end

		local a = line:match("^author (.+)")
		if a then
			current.author = a
		end

		local t = line:match("^author%-time (%d+)")
		if t then
			current.author_time = tonumber(t)
		end
		local subject = line:match("^summary (.+)$")
		if subject then
			current.subject = subject
		end

		-- filename 是每个 commit 块的最后一个字段行，之后紧跟代码行
		-- 以 filename 为触发点记录一条 annotation
		local path = line:match("^filename (.+)$")
		if path then
			local author = current.author or "Unknown"
			local author_time = current.author_time or 0
			local text
			if author == "Not Committed Yet" then
				text = "Not Committed"
			else
				local today = os.date("*t")
				local commit = os.date("*t", author_time)
				local date
				if commit.year == today.year and commit.month == today.month and commit.day == today.day then
					date = "Today    "
				else
					local yesterday = os.date("*t", os.time() - 86400)
					if
						commit.year == yesterday.year
						and commit.month == yesterday.month
						and commit.day == yesterday.day
					then
						date = "Yesterday"
					else
						date = os.date("%y/%m/%d ", author_time)
					end
				end
				text = string.format("%s %s", date, author)
			end
			table.insert(annotations, {
				text = text,
				author_time = author_time,
				sha = current.sha or "",
				path = blame_path(path),
				orig_line = current.orig_line,
				parent_blob = current.parent_blob,
				subject = current.subject,
				uncommitted = (author == "Not Committed Yet"),
			})
			current = {}
		end
	end

	return annotations
end

local AGE_STEPS = 12

local function blend_color(first, last, ratio)
	local function channel(shift)
		local from = bit.band(bit.rshift(first, shift), 0xff)
		local to = bit.band(bit.rshift(last, shift), 0xff)
		return math.floor(from + ratio * (to - from))
	end
	return string.format("#%02x%02x%02x", channel(16), channel(8), channel(0))
end

local function define_highlights()
	-- Older commits are cool gray-blue, newer commits warm orange.
	local light = vim.o.background == "light"
	local old_bg, new_bg = 0x252830, 0x7a4a1a
	local old_fg, new_fg = 0x606878, 0xf0c080
	if light then
		old_bg, new_bg = 0xedf1f6, 0xffd7a3
		old_fg, new_fg = 0x414f63, 0x693706
	end
	for i = 1, AGE_STEPS do
		local ratio = (i - 1) / (AGE_STEPS - 1)
		vim.api.nvim_set_hl(0, "GitAnnotateAge" .. i, {
			bg = blend_color(old_bg, new_bg, ratio),
			fg = blend_color(old_fg, new_fg, ratio),
		})
	end
	-- 未提交行：继承 DiffAdd 配色，加斜体
	local diffadd = vim.api.nvim_get_hl(0, { name = "DiffAdd", link = false })
	vim.api.nvim_set_hl(0, "GitAnnotateUncommitted", {
		default = true,
		bg = diffadd.bg,
		fg = diffadd.fg,
		italic = true,
	})
end

--- 根据时间戳计算渐变高亮
--- @param annotations {text: string, author_time: integer}[]
--- @param buf integer
local function apply_highlights(annotations, buf)
	-- 计算时间范围（忽略未提交行 time=0）
	local min_t, max_t
	for _, ann in ipairs(annotations) do
		local t = ann.author_time
		if t > 0 then
			if not min_t or t < min_t then
				min_t = t
			end
			if not max_t or t > max_t then
				max_t = t
			end
		end
	end
	min_t = min_t or 0
	max_t = max_t or min_t

	local ns = vim.api.nvim_create_namespace("git_annotate")
	for idx, ann in ipairs(annotations) do
		local hl_group
		if ann.uncommitted then
			hl_group = "GitAnnotateUncommitted"
		else
			local t = ann.author_time
			local ratio = (max_t == min_t) and 1 or (t - min_t) / (max_t - min_t)
			local bucket = math.min(AGE_STEPS, math.floor(ratio * (AGE_STEPS - 1)) + 1)
			hl_group = "GitAnnotateAge" .. bucket
		end
		vim.api.nvim_buf_set_extmark(buf, ns, idx - 1, 0, {
			end_row = idx,
			end_col = 0,
			hl_group = hl_group,
			hl_eol = true,
		})
	end
end

--- 判断是否为未提交行
--- @param sha string
--- @return boolean
local function is_uncommitted(sha)
	return not sha or sha == "" or sha:match("^0+$")
end

--- Open the first associated GitHub pull request, falling back to the selected commit URL.
--- @param commit_url string
--- @param open fun(url: string)
local function open_pull_request_or_commit(commit_url, open)
	local repo, sha = commit_url:match("^https://github%.com/([^/]+/[^/]+)/commit/(%x+)$")
	if not repo then
		open(commit_url)
		return
	end

	local endpoint = ("repos/%s/commits/%s/pulls?per_page=1"):format(repo, sha)
	local started = pcall(vim.system,
		{ "gh", "api", "--hostname", "github.com", endpoint, "--jq", ".[].html_url" },
		{ text = true, timeout = 5000 },
		vim.schedule_wrap(function(result)
			local pr_url = vim.trim(result.stdout or "")
			open(result.code == 0 and pr_url ~= "" and pr_url or commit_url)
		end)
	)
	if not started then
		open(commit_url)
	end
end

--- Browse the selected commit from the source window so Snacks resolves the correct remote.
--- @param sha? string
--- @param main_win integer
local function open_commit_browser(sha, main_win)
	if is_uncommitted(sha) then
		vim.notify("Git annotate: uncommitted changes have no commit page", vim.log.levels.WARN)
		return
	end
	if not vim.api.nvim_win_is_valid(main_win) then
		vim.notify("Git annotate: source window closed", vim.log.levels.WARN)
		return
	end
	local ok, snacks = pcall(require, "snacks")
	if not ok or not snacks.gitbrowse then
		vim.notify("Git annotate: O requires snacks.nvim", vim.log.levels.WARN)
		return
	end
	-- 侧栏和 picker 都是临时 buffer；从源文件窗口解析仓库，避免使用错误的 cwd。
	vim.api.nvim_win_call(main_win, function()
		local config = snacks.config.gitbrowse
		snacks.gitbrowse({
			what = "commit",
			commit = sha,
			notify = false,
			open = function(commit_url)
				open_pull_request_or_commit(commit_url, function(url)
					if config.notify ~= false then
						snacks.notify("Opening " .. url, { title = "Git Browse" })
					end
					local open = config.open or vim.ui.open
					open(url)
				end)
			end,
		})
	end)
end

--- 判断 commit 是否为根提交
--- @param sha string
--- @param callback fun(root: boolean?, err: string?)
--- @param cwd? string
local function is_root_commit(sha, callback, cwd)
	return vim.system(
		{ "git", "rev-list", "--parents", "-n", "1", sha },
		{ text = true, cwd = cwd },
		vim.schedule_wrap(function(result)
			if result.code ~= 0 then
				local message = vim.trim(result.stderr or "")
				callback(nil, message ~= "" and message or "git rev-list failed")
				return
			end

			local commits = {}
			for commit in (result.stdout or ""):gmatch("%S+") do
				table.insert(commits, commit)
			end
			if #commits == 0 then
				callback(nil, "git rev-list returned no commit")
				return
			end
			callback(#commits == 1)
		end)
	)
end

--- 有界收集命令输出，超过上限后终止子进程
--- @param command string[]
--- @param callback fun(result: {code: integer, signal: integer, stdout: string, stderr: string, truncated: boolean})
--- @param cwd? string
--- @return vim.SystemObj
local function collect_bounded(command, callback, cwd)
	local stdout_chunks = {}
	local stderr_chunks = {}
	local stdout_bytes = 0
	local stderr_bytes = 0
	local truncated = false
	local stopped = false
	local kill_pending = false
	local process

	local function stop_process()
		if stopped then
			return
		end
		stopped = true
		if process then
			pcall(process.kill, process, 15)
		else
			kill_pending = true
		end
	end

	local function collect_stdout(err, data)
		if err then
			table.insert(stderr_chunks, tostring(err))
		end
		if not data or truncated then
			return
		end

		local remaining = MAX_DIFF_PREVIEW_BYTES - stdout_bytes
		if #data > remaining then
			if remaining > 0 then
				table.insert(stdout_chunks, data:sub(1, remaining))
				stdout_bytes = stdout_bytes + remaining
			end
			truncated = true
			stop_process()
			return
		end

		table.insert(stdout_chunks, data)
		stdout_bytes = stdout_bytes + #data
	end

	local function collect_stderr(err, data)
		if err then
			data = tostring(err) .. (data or "")
		end
		if not data or stderr_bytes >= MAX_DIFF_PREVIEW_BYTES then
			return
		end
		local remaining = MAX_DIFF_PREVIEW_BYTES - stderr_bytes
		data = data:sub(1, remaining)
		table.insert(stderr_chunks, data)
		stderr_bytes = stderr_bytes + #data
	end

	process = vim.system(
		command,
		{
			text = true,
			cwd = cwd,
			stdout = collect_stdout,
			stderr = collect_stderr,
		},
		vim.schedule_wrap(function(result)
			callback({
				code = result.code,
				signal = result.signal,
				stdout = table.concat(stdout_chunks),
				stderr = table.concat(stderr_chunks),
				truncated = truncated,
			})
		end)
	)

	if kill_pending then
		pcall(process.kill, process, 15)
	end
	return process
end

--- 解析 diff 命令输出并添加保护提示
--- @param output string
--- @param truncated boolean
--- @return string[]
local function diff_lines(output, truncated)
	local lines = vim.split(output, "\n", { plain = true })
	if #lines > 0 and lines[#lines] == "" then
		table.remove(lines)
	end
	if truncated then
		table.insert(lines, "")
		table.insert(lines, "[Git annotate: diff preview truncated at 2 MiB.]")
	end
	return lines
end

--- 读取提交信息，供侧边栏与 picker 共用
--- @param sha string
--- @param cwd string
--- @param callback fun(lines: string[]?, err?: string)
--- @return vim.SystemObj?
local function load_commit_info(sha, cwd, callback)
	if is_uncommitted(sha) then
		callback({ "Not committed yet" })
		return
	end
	return collect_bounded({
		"git",
		"show",
		"--no-patch",
		"--format=commit %h%nauthor:  %an <%ae>%ndate:    %ad%n%n%s%n%b",
		"--date=format-local:%Y-%m-%d %H:%M",
		sha,
	}, function(result)
		if result.code ~= 0 and not result.truncated then
			callback(nil, result.stderr ~= "" and result.stderr or "failed to load commit info")
			return
		end
		local lines = vim.split(result.stdout, "\n", { plain = true })
		while #lines > 1 and lines[#lines] == "" do
			table.remove(lines)
		end
		if result.truncated then
			table.insert(lines, "[Git annotate: commit info truncated at 2 MiB.]")
		end
		callback(lines)
	end, cwd)
end

--- 文件列表标题使用作者与本地时间；完整信息仍通过 K 查看
local function commit_files_title(lines)
	local author = lines and lines[2] and lines[2]:match("^author:%s*(.*)")
	local date, time
	if lines and lines[3] then
		date, time = lines[3]:match("^date:%s*(%d%d%d%d%-%d%d%-%d%d) (%d%d:%d%d)$")
	end
	if not author or not date then
		return "Commit info unavailable"
	end
	-- Omit the email address in the compact title.
	author = author:gsub("%s*<[^<>]*>$", "")
	if date == os.date("%Y-%m-%d") then
		return author .. "  Today " .. time
	end
	local year, month, day = date:match("(%d+)%-(%d+)%-(%d+)")
	return string.format("%s  %d/%d/%d, %s", author, tonumber(year), tonumber(month), tonumber(day), time)
end

local function annotation_title(annotation)
	return is_uncommitted(annotation.sha) and WORKING_TREE_TITLE or annotation.subject or annotation.sha:sub(1, 8)
end

local function annotated_diff_command(annotation)
	local command = { "git", "--literal-pathspecs", "diff", "--no-ext-diff", "--no-color" }
	if is_uncommitted(annotation.sha) then
		vim.list_extend(command, { annotation.parent_blob or "HEAD", "--", annotation.path })
	elseif annotation.parent_blob then
		vim.list_extend(command, { annotation.parent_blob, annotation.sha .. ":" .. annotation.path })
	else
		-- Newly added files, including root commits, have no previous blob in blame.
		command = { "git", "--literal-pathspecs", "show", "--format=", "--root", "--first-parent",
			"--no-ext-diff", "--no-color", annotation.sha, "--", annotation.path }
	end
	return command
end

local function load_hunk(annotation, cwd, callback)
	return collect_bounded(annotated_diff_command(annotation), function(result)
		if result.truncated then
			callback(nil, "File diff exceeds the 2 MiB preview limit")
			return
		elseif result.code ~= 0 then
			callback(nil, vim.trim(result.stderr))
			return
		end
		local diff = require("snacks.picker.source.diff").parse(diff_lines(result.stdout, false))
		for _, block in ipairs(diff.blocks) do
			for _, hunk in ipairs(block.hunks) do
				local offset = annotation.orig_line - hunk.right.line
				if offset >= 0 and offset < hunk.right.count then
					callback(vim.list_extend(block.header, hunk.diff))
					return
				end
			end
		end
		callback(nil, "No hunk found for the annotated line")
	end, cwd)
end

--- Share focus, cancellation and dismissal between the sidebar's two hover windows.
local function show_sidebar_float(key, ann_win, ann_buf, load, render, title)
	local cursor = vim.api.nvim_win_get_cursor(ann_win)
	local active = hover_requests[ann_buf]
	if active then
		if active.key == key and vim.deep_equal(active.cursor, cursor) then
			active.focus()
			return
		end
		active.close()
	end

	local closed = false
	local float_win, process
	local focus_requested = false
	local group = vim.api.nvim_create_augroup("GitAnnotateHover" .. ann_buf, { clear = true })
	local function close()
		if closed then
			return
		end
		closed = true
		hover_requests[ann_buf] = nil
		vim.api.nvim_del_augroup_by_id(group)
		if process then
			pcall(process.kill, process, 15)
		end
		if float_win and vim.api.nvim_win_is_valid(float_win) then
			vim.api.nvim_win_close(float_win, true)
		end
	end
	local function focus()
		focus_requested = true
		if float_win and vim.api.nvim_win_is_valid(float_win) then
			vim.api.nvim_set_current_win(float_win)
		end
	end
	local hover = { close = close, focus = focus, key = key }
	hover_requests[ann_buf] = hover
	local function close_after_leave()
		-- Wait until the destination window is known, allowing sidebar -> hover focus.
		vim.schedule(function()
			if not closed and vim.api.nvim_get_current_win() ~= float_win then
				close()
			end
		end)
	end
	vim.api.nvim_create_autocmd("CursorMoved", {
		buffer = ann_buf,
		group = group,
		callback = function()
			if not vim.deep_equal(vim.api.nvim_win_get_cursor(ann_win), hover.cursor) then
				close()
			end
		end,
	})
	vim.api.nvim_create_autocmd("BufWipeout", {
		buffer = ann_buf,
		group = group,
		callback = close,
	})
	vim.api.nvim_create_autocmd({ "BufLeave", "WinLeave" }, {
		buffer = ann_buf,
		group = group,
		callback = close_after_leave,
	})
	vim.api.nvim_create_autocmd("WinClosed", {
		pattern = tostring(ann_win),
		group = group,
		callback = close,
	})

	local function show(lines)
		if closed then
			return
		end
		if
			not vim.api.nvim_win_is_valid(ann_win)
			or vim.api.nvim_get_current_win() ~= ann_win
			or vim.api.nvim_win_get_buf(ann_win) ~= ann_buf
			or not vim.deep_equal(vim.api.nvim_win_get_cursor(ann_win), hover.cursor)
		then
			close()
			return
		end
		while #lines > 1 and lines[#lines] == "" do
			table.remove(lines)
		end
		local float_buf = float_win and vim.api.nvim_win_get_buf(float_win) or vim.api.nvim_create_buf(false, true)
		vim.bo[float_buf].bufhidden = "wipe"
		if render then
			render(float_buf, lines)
			lines = vim.api.nvim_buf_get_lines(float_buf, 0, -1, false)
		else
			vim.api.nvim_buf_set_lines(float_buf, 0, -1, false, lines)
			vim.bo[float_buf].filetype = "git"
		end
		vim.bo[float_buf].modifiable = false
		local width = title and vim.fn.strdisplaywidth(title) + 2 or 0
		for _, line in ipairs(lines) do
			width = math.max(width, vim.fn.strdisplaywidth(line))
		end
		width = math.max(1, math.min(math.max(width, 20), math.floor(vim.o.columns * 0.7)))
		local height = math.max(1, math.min(#lines, vim.o.lines - 4))
		local config = {
			relative = "cursor",
			row = 1,
			col = 0,
			width = width,
			height = height,
			style = "minimal",
			border = "rounded",
			title = title,
			zindex = 50,
		}
		if float_win then
			vim.api.nvim_win_set_config(float_win, config)
			vim.api.nvim_win_set_cursor(float_win, { 1, 0 })
			return
		end
		float_win = vim.api.nvim_open_win(float_buf, false, config)
		vim.wo[float_win].wrap = render == nil
		local function dismiss()
			close()
			if vim.api.nvim_win_is_valid(ann_win) and vim.api.nvim_win_get_buf(ann_win) == ann_buf then
				vim.api.nvim_set_current_win(ann_win)
			end
		end
		for _, lhs in ipairs({ "q", "<Esc>", key }) do
			vim.keymap.set("n", lhs, dismiss, { buffer = float_buf, silent = true, desc = "Close preview" })
		end
		vim.api.nvim_create_autocmd({ "BufLeave", "WinLeave" }, {
			buffer = float_buf,
			group = group,
			callback = close_after_leave,
		})
		vim.api.nvim_create_autocmd("WinClosed", {
			pattern = tostring(float_win),
			group = group,
			callback = function()
				float_win = nil
				close()
			end,
		})
		if focus_requested then
			focus()
		end
	end

	function hover.refresh(target)
		hover.cursor = target
		if process then
			pcall(process.kill, process, 15)
		end
		process = load(function(lines, err)
			-- Each jump owns a new cursor table, even when jumping back to the same line.
			if closed or hover.cursor ~= target then
				return
			end
			process = nil
			if not lines then
				close()
				vim.notify("Git annotate: " .. err, vim.log.levels.ERROR)
				return
			end
			show(lines)
		end, target[1])
	end
	hover.refresh(cursor)
end

--- Format fancy diffs off the UI thread; retain the original oversized-output guard.
local function render_commit_preview(ctx, state, lines, truncated, valid, finish)
	if ctx.picker.opts.previewers.diff.style == "fancy" and not truncated then
		local renderer = require("git_annotate.preview")
		if not state.renderer or state.renderer.closed then
			local ok, session = pcall(renderer.new)
			if not ok then
				finish(tostring(session))
				return
			end
			state.renderer = session
		end
		renderer.render(state.renderer, ctx, lines, valid, finish)
		return
	end
	ctx.preview:reset()
	ctx.preview:set_lines(lines)
	ctx.preview:highlight({ ft = "git" })
	finish()
end

--- Cancel an obsolete diff before starting another request or closing its picker.
local function cancel_preview(state)
	state.preview_request = nil
	if state.renderer then
		require("git_annotate.preview").cancel(state.renderer)
	end
	if state.preview_process then
		pcall(state.preview_process.kill, state.preview_process, 15)
		state.preview_process = nil
	end
end

local function cancel_timer(timer)
	if timer and not timer:is_closing() then
		timer:stop()
		timer:close()
	end
end

--- 获取文件变更的路径（rename/copy 同时包含旧新路径）
--- @param item table
--- @return string[]
local function change_paths(item)
	local paths = {}
	if item.rename then
		table.insert(paths, item.rename)
	end
	if item.file then
		table.insert(paths, item.file)
	end
	return paths
end

--- 生成单文件 diff 命令
--- @param state {working: boolean, sha?: string, root?: boolean, cwd: string, opened_file?: boolean}
--- @param item table
--- @return string[], boolean allow_exit_one
local function file_diff_command(state, item)
	local paths = change_paths(item)
	if state.working then
		if item.status == "??" then
			return { "git", "--no-pager", "diff", "--no-index", "--", "/dev/null", item.file }, true
		end
		local command = { "git", "--no-pager", "diff", "--no-ext-diff", "HEAD", "--" }
		vim.list_extend(command, paths)
		return command, false
	end

	if state.root then
		local command = { "git", "--no-pager", "diff-tree", "--root", "--no-commit-id", "-p", state.sha, "--" }
		vim.list_extend(command, paths)
		return command, false
	end

	local command = { "git", "--no-pager", "diff", "--no-ext-diff", state.sha .. "^", state.sha, "--" }
	vim.list_extend(command, paths)
	return command, false
end

--- @param result {code: integer, truncated: boolean}
--- @param allow_exit_one boolean
--- @return boolean
local function diff_succeeded(result, allow_exit_one)
	return result.code == 0 or result.truncated or (allow_exit_one and result.code == 1)
end

--- Find the first changed line on the new side, skipping leading context.
local function first_change_line(output)
	local diff = require("snacks.picker.source.diff").parse(vim.split(output, "\n", { plain = true }))
	for _, block in ipairs(diff.blocks) do
		local hunk = not block.delete and block.hunks[1]
		if hunk then
			local line = hunk.right.line
			if hunk.right.count == 0 then
				return line + 1
			end
			for i = 2, #hunk.diff do
				if hunk.diff[i]:sub(1, 1) ~= " " then
					break
				end
				line = line + 1
			end
			return line
		end
	end
end

-- Translate a revision line through zero-context edits into the live buffer.
-- A removed line lands at the deletion boundary.
local function buffer_line(line, edits, line_count)
	local offset = 0
	for _, edit in ipairs(edits) do
		local old, removed, new, added = unpack(edit)
		if line < old or (removed == 0 and line == old) then
			break
		elseif line < old + removed then
			local target = added == 0 and new + 1 or new + math.min(line - old, added - 1)
			return math.min(target, line_count)
		end
		offset = offset + added - removed
	end
	return math.max(1, math.min(line + offset, line_count))
end

local function jump_to_file_hunk(picker, item, action, annotation, cwd, main_win, source_buf)
	if not item then
		return
	end
	local function source_open()
		return vim.api.nvim_win_is_valid(main_win) and vim.api.nvim_win_get_buf(main_win) == source_buf
	end
	if not source_open() then
		vim.notify("Git annotate: source file is no longer open", vim.log.levels.WARN)
		return
	end
	local function jump(original, err)
		if picker.closed or not picker:is_focused() or picker:current() ~= item or not source_open() then
			return
		end
		if err then
			vim.notify("Git annotate: " .. err, vim.log.levels.ERROR)
			return
		end
		local edits = {}
		if original then
			local lines = vim.api.nvim_buf_get_lines(source_buf, 0, -1, false)
			local current = table.concat(lines, "\n") .. (vim.bo[source_buf].endofline and "\n" or "")
			local diff = vim.text and vim.text.diff or vim.diff
			edits = diff(original, current, { result_type = "indices" })
		end
		local targets = {}
		local line_count = vim.api.nvim_buf_line_count(source_buf)
		for _, selected in ipairs(picker:selected({ fallback = true })) do
			local line = first_change_line(selected.diff) or selected.pos[1]
			local row = buffer_line(line, edits, line_count)
			targets[#targets + 1] = vim.tbl_extend("force", selected, { buf = source_buf, pos = { row, 0 } })
		end
		picker.list:set_selected(targets)
		picker.main = main_win
		Snacks.picker.actions.jump(picker, item, action)
	end
	if is_uncommitted(annotation.sha) then
		if not vim.bo[source_buf].modified then
			return jump()
		end
		local ok, lines = pcall(vim.fn.readfile, vim.api.nvim_buf_get_name(source_buf), "b")
		if not ok then
			return jump(nil, lines)
		end
		local original = table.concat(lines, "\n"):gsub("\r\n", "\n")
		return jump(original)
	end
	vim.system(
		{ "git", "cat-file", "blob", annotation.sha .. ":" .. annotation.path },
		{ cwd = cwd, text = true },
		vim.schedule_wrap(function(result)
			if result.code ~= 0 then
				return jump(nil, vim.trim(result.stderr))
			end
			jump(result.stdout)
		end)
	)
end

--- diff 标题仅展示提交主题，文件路径由 diff 内容展示
local function commit_preview_title(state)
	local title = state.working and WORKING_TREE_TITLE or state.subject or "Loading commit info…"
	return title .. (state.preview_truncated and " [truncated]" or "")
end

--- 为 Snacks picker 异步预览选中文件，并限制最大输出
--- @param ctx snacks.picker.preview.ctx
--- @param state {working: boolean, sha?: string, root?: boolean, cwd: string}
local function preview_file_change(ctx, state)
	cancel_preview(state)
	local request = {}
	state.preview_request = request
	if state.loading then
		ctx.preview:reset()
		ctx.preview:set_title(commit_preview_title(state))
		ctx.preview:set_lines({ "Loading changed files…" })
		return
	end
	if not ctx.item.file then
		ctx.preview:notify("file is missing", "error", { item = false })
		return
	end

	local revision = state.revision
	state.preview_truncated = false
	ctx.preview:reset()
	ctx.preview:set_title(commit_preview_title(state))

	local function preview_is_valid()
		return not ctx.picker.closed
			and state.revision == revision
			and state.preview_request == request
			and ctx.preview.item == ctx.item
			and ctx.picker:current() == ctx.item
			and ctx.preview.win:buf_valid()
	end

	-- 快速切换时不显示加载提示；过期或已完成的请求不能覆盖当前预览。
	local completed = false
	vim.defer_fn(function()
		if not completed and preview_is_valid() and not vim.b[ctx.preview.win.buf].git_annotate_rendering then
			ctx.preview:set_lines({ "Loading diff…" })
		end
	end, DIFF_LOADING_DELAY_MS)

	local function show_error(message)
		if not preview_is_valid() then
			return
		end
		ctx.preview:reset()
		ctx.preview:set_title(commit_preview_title(state))
		ctx.preview:set_lines({ "Git annotate: " .. message })
	end

	local command, allow_exit_one = file_diff_command(state, ctx.item)
	state.preview_process = collect_bounded(command, function(result)
		if not preview_is_valid() then
			return
		end
		state.preview_process = nil
		if not diff_succeeded(result, allow_exit_one) then
			completed = true
			show_error(result.stderr ~= "" and result.stderr or "git diff failed")
			return
		end

		render_commit_preview(
			ctx,
			state,
			diff_lines(result.stdout, result.truncated),
			result.truncated,
			preview_is_valid,
			function(err)
				completed = true
				if not preview_is_valid() then
					return
				end
				if err then
					show_error(err)
					return
				end
				state.preview_truncated = result.truncated
				ctx.preview:set_title(commit_preview_title(state))
				ctx.picker:update_titles()
			end
		)
	end, state.cwd)
end

--- 解析 git diff --name-status -z 输出
--- @param output string
--- @param cwd string
--- @return table[]
local function parse_changed_files(output, cwd)
	local fields = vim.split(output, "\0", { plain = true, trimempty = true })
	local items = {}
	local i = 1
	while i <= #fields do
		local raw_status = fields[i]
		i = i + 1
		local status = raw_status and raw_status:sub(1, 1) or ""
		local old_file, file
		if status == "R" or status == "C" then
			old_file, file = fields[i], fields[i + 1]
			i = i + 2
		else
			file = fields[i]
			i = i + 1
		end

		if file and file ~= "" and status:match("[AMDRCT]") then
			table.insert(items, {
				text = old_file and (old_file .. " " .. file) or file,
				file = file,
				rename = old_file,
				status = (status == "T" and "M" or status) .. " ",
				change_status = raw_status,
				cwd = cwd,
			})
		end
	end
	return items
end

--- 异步加载 commit 与第一父提交之间的文件列表
--- @param sha string
--- @param cwd string
--- @param callback fun(items: table[]?, root: boolean?, err: string?, truncated: boolean?)
local function load_commit_files(sha, cwd, callback)
	local cancelled = false
	local process
	process = is_root_commit(sha, function(root, err)
		if cancelled then
			return
		end
		if root == nil then
			callback(nil, nil, err)
			return
		end

		local command
		if root then
			command = {
				"git",
				"--no-pager",
				"diff-tree",
				"--root",
				"--no-commit-id",
				"--name-status",
				"-r",
				"-z",
				"-M",
				sha,
			}
		else
			command = { "git", "--no-pager", "diff", "--name-status", "-z", "-M", sha .. "^", sha }
		end

		process = collect_bounded(command, function(result)
			if cancelled then
				return
			end
			if result.code ~= 0 and not result.truncated then
				callback(nil, root, result.stderr ~= "" and result.stderr or "git diff failed")
				return
			end
			callback(parse_changed_files(result.stdout, cwd), root, nil, result.truncated)
		end, cwd)
	end, cwd)
	return function()
		cancelled = true
		if process then
			pcall(process.kill, process, 15)
		end
	end
end

--- @param cwd string
--- @param file string
--- @return string
local function absolute_path(cwd, file)
	if file:sub(1, 1) == "/" then
		return vim.fs.normalize(file)
	end
	return vim.fs.normalize(cwd .. "/" .. file)
end

--- 打开 picker 后定位到 annotate 对应的当前文件
--- @param picker snacks.Picker
--- @param source_file string
--- @param fallback_cwd string
--- @param attempt? integer
local function focus_picker_file(picker, source_file, fallback_cwd, attempt, valid)
	if picker.closed then
		return
	end
	if valid and not valid() then
		return
	end
	attempt = attempt or 1
	local source_path = vim.fs.normalize(source_file)
	for index, item in ipairs(picker:items()) do
		local cwd = item.cwd or fallback_cwd
		local file_matches = item.file and absolute_path(cwd, item.file) == source_path
		local rename_matches = item.rename and absolute_path(cwd, item.rename) == source_path
		if file_matches or rename_matches then
			picker.list:view(index)
			Snacks.picker.actions.list_scroll_center(picker)
			return
		end
	end

	if attempt < 50 then
		vim.defer_fn(function()
			focus_picker_file(picker, source_file, fallback_cwd, attempt + 1, valid)
		end, 20)
	end
end

--- 构建 commit/working tree 共用的文件 + diff picker 配置
--- @param state {working: boolean, sha?: string, root?: boolean, cwd: string, path?: string}
--- @param ann_win integer
--- @param main_win integer
--- @param source_file string
--- @return table
local function change_picker_opts(state, ann_win, main_win, source_file)
	local info_lines, info_process, info_float
	local show_tests = false
	local filter_float
	local info_request = 0
	local files_cancel, active_picker
	local switch_timer
	local switch_commit
	state.revision = 0
	local history = require("git_annotate.history").new({
		cwd = state.cwd,
		sha = state.sha,
		path = state.path,
		working = state.working,
		format = function(item)
			return Snacks.picker.format.git_log(item, active_picker)
		end,
		on_select = function(item)
			if active_picker and not active_picker.closed then
				switch_commit(active_picker, item, filter_float ~= nil)
			end
		end,
	})
	if state.working then
		info_lines = { "Working Tree", "Not committed yet" }
	end

	local function set_info_lines(win, lines)
		if win and win:buf_valid() then
			vim.bo[win.buf].modifiable = true
			vim.api.nvim_buf_set_lines(win.buf, 0, -1, false, lines)
			vim.bo[win.buf].modifiable = false
		end
	end

	local function load_info(picker)
		info_request = info_request + 1
		local request = info_request
		if info_process then
			pcall(info_process.kill, info_process, 15)
			info_process = nil
		end
		if info_lines then
			picker.title = state.working and "Working Tree Changes" or commit_files_title(info_lines)
			picker:update_titles()
			set_info_lines(info_float, info_lines)
			return
		end
		set_info_lines(info_float, { "Loading commit info…" })
		info_process = load_commit_info(state.sha, state.cwd, function(lines, err)
			if picker.closed or request ~= info_request then
				return
			end
			info_process = nil
			info_lines = lines or vim.split("Git annotate: " .. err, "\n", { plain = true, trimempty = true })
			picker.title = commit_files_title(lines)
			state.subject = lines and (lines[5] and lines[5] ~= "" and lines[5] or "(No commit message)")
				or state.subject
				or "Commit info unavailable · K: details"
			picker.preview:set_title(commit_preview_title(state))
			picker:update_titles()
			set_info_lines(info_float, info_lines)
		end)
	end

	switch_commit = function(picker, item, immediate)
		cancel_timer(switch_timer)
		switch_timer = nil
		cancel_preview(state)
		state.revision = state.revision + 1
		local revision = state.revision
		local function valid()
			return not picker.closed and state.revision == revision
		end
		if files_cancel then
			files_cancel()
			files_cancel = nil
		end
		info_request = info_request + 1
		if info_process then
			pcall(info_process.kill, info_process, 15)
			info_process = nil
		end
		state.sha, state.working, state.root = item.sha, item.working == true, nil
		state.subject, state.preview_truncated = item.subject, false
		state.items, state.loading = {}, not state.working
		info_lines = state.working and { "Working Tree", "Not committed yet" } or nil
		picker.title = state.working and "Working Tree Changes" or "Loading commit info…"
		picker.preview.item = nil
		picker.preview:reset()
		picker.preview:set_title(commit_preview_title(state))
		picker.preview:set_lines({ "Loading changed files…" })
		set_info_lines(info_float, { "Loading commit info…" })
		picker.input:set("", "")
		picker.finder:abort()
		picker.matcher:abort()
		picker.list:set_selected()
		picker.list:clear()
		local function refresh(message)
			picker:find({
				on_done = function()
					if not valid() then
						return
					end
					picker.list:view(1)
					if picker.list:count() > 0 then
						focus_picker_file(picker, source_file, state.cwd, nil, valid)
						picker:show_preview()
					else
						picker.preview:reset()
						picker.preview:set_title(commit_preview_title(state))
						picker.preview:set_lines(vim.split(message or "No changed files", "\n", { plain = true }))
						picker:update_titles()
					end
				end,
			})
		end
		local function load_details()
			switch_timer = nil
			if not valid() then
				return
			end
			load_info(picker)
			if state.working then
				refresh()
				return
			end
			files_cancel = load_commit_files(state.sha, state.cwd, function(items, root, err, truncated)
				if not valid() then
					return
				end
				files_cancel = nil
				state.loading, state.root, state.items = false, root, items or {}
				if truncated then
					vim.notify("Git annotate: changed file list truncated at 2 MiB", vim.log.levels.WARN)
				end
				refresh(err and "Git annotate: " .. err or nil)
			end)
		end
		if immediate then
			load_details()
		else
			switch_timer = vim.defer_fn(load_details, DETAIL_DELAY_MS)
		end
	end

	local function show_info(picker)
		if info_float and info_float:win_valid() then
			info_float:focus()
			return
		end
		local origin = vim.api.nvim_get_current_win()
		info_float = Snacks.win({
			text = info_lines or { "Loading commit info…" },
			enter = true,
			width = 0.75,
			height = 0.6,
			border = "rounded",
			title = " Commit Info ",
			zindex = picker.layout.root.opts.zindex + 10,
			bo = { filetype = "git", modifiable = false, bufhidden = "wipe" },
			wo = { wrap = true },
			keys = { q = "close", ["<Esc>"] = "close", K = "close" },
			on_close = function()
				if not picker.closed and vim.api.nvim_win_is_valid(origin) then
					vim.api.nvim_set_current_win(origin)
				end
			end,
		})
	end

	local preview_origin, preview_origin_mode = "list", "n"
	local function toggle_diff_focus(picker)
		local current = picker:current_win()
		if current ~= "preview" then
			preview_origin = current == "input" and "input" or "list"
			preview_origin_mode = vim.fn.mode():sub(1, 1)
			vim.cmd.stopinsert()
			picker:focus("preview", { show = true })
			return
		end
		local origin, mode = preview_origin, preview_origin_mode
		picker:focus(origin, { show = true })
		vim.schedule(function()
			if picker.closed or picker:current_win() ~= origin then
				return
			end
			if origin == "input" and mode == "i" then
				vim.cmd.startinsert({ bang = true })
			else
				vim.cmd.stopinsert()
			end
		end)
	end

	local function filter_commits(picker)
		if filter_float and filter_float:win_valid() then
			filter_float:focus()
			return
		end
		local origin = vim.api.nvim_get_current_win()
		local previous, previous_index = history.filter, history.index
		local accepted = false
		local filter_timer
		filter_float = Snacks.win({
			text = history.filter,
			enter = true,
			width = 0.8,
			height = 1,
			row = function()
				return vim.o.lines - 4
			end,
			border = "rounded",
			title = " Filter commits · Enter: apply · Esc: cancel ",
			backdrop = false,
			zindex = picker.layout.root.opts.zindex + 10,
			bo = { filetype = "gitannotate_filter", modifiable = true, bufhidden = "wipe" },
			b = { completion = false },
			keys = {
				q = false,
				["<Esc>"] = { "close", mode = { "n", "i" } },
				["<C-c>"] = { "close", mode = { "n", "i" } },
				["<CR>"] = {
					function(win)
						history:set_filter(win:text())
						accepted = true
						win:close()
					end,
					mode = { "n", "i" },
				},
			},
			on_close = function()
				cancel_timer(filter_timer)
				filter_float = nil
				vim.cmd.stopinsert()
				if history.closed then
					return
				end
				if not accepted then
					history:set_filter(previous, previous_index)
				end
				vim.schedule(function()
					if not picker.closed and not filter_float and vim.api.nvim_win_is_valid(origin) then
						vim.api.nvim_set_current_win(origin)
					end
				end)
			end,
		})
		filter_float:on({ "TextChanged", "TextChangedI" }, function(win)
			cancel_timer(filter_timer)
			filter_timer = vim.defer_fn(function()
				filter_timer = nil
				if not picker.closed and filter_float == win and win:win_valid() then
					history:set_filter(win:text())
				end
			end, FILTER_DELAY_MS)
		end, { buf = true })
		vim.cmd.startinsert({ bang = true })
	end

	local function open_file(picker, item)
		if not item or not item.file then
			return
		end
		local path = absolute_path(item.cwd or state.cwd, item.file)
		local stat = vim.uv.fs_stat(path)
		if not stat or stat.type ~= "file" then
			vim.notify("Git annotate: file no longer exists: " .. path, vim.log.levels.WARN)
			return
		end
		if not vim.api.nvim_win_is_valid(main_win) then
			vim.notify("Git annotate: source window closed", vim.log.levels.WARN)
			return
		end
		local revision = state.revision
		local source_buf = vim.api.nvim_win_get_buf(main_win)
		local command, allow_exit_one = file_diff_command(state, item)
		collect_bounded(command, function(result)
			if picker.closed or state.revision ~= revision or picker:current() ~= item then
				return
			end
			if not vim.api.nvim_win_is_valid(main_win) or vim.api.nvim_win_get_buf(main_win) ~= source_buf then
				return
			end
			local current_stat = vim.uv.fs_stat(path)
			if not current_stat or current_stat.type ~= "file" then
				vim.notify("Git annotate: file no longer exists: " .. path, vim.log.levels.WARN)
				return
			end
			local line
			if diff_succeeded(result, allow_exit_one) then
				line = first_change_line(result.stdout)
			else
				vim.notify("Git annotate: unable to locate first hunk: " .. result.stderr, vim.log.levels.WARN)
			end
			local ok, err = pcall(vim.api.nvim_win_call, main_win, function()
				vim.cmd.edit({ args = { path } })
				if line then
					line = math.max(1, math.min(line, vim.api.nvim_buf_line_count(0)))
					vim.api.nvim_win_set_cursor(main_win, { line, 0 })
					vim.cmd("normal! zvzz")
				end
			end)
			if not ok then
				vim.notify("Git annotate: " .. tostring(err), vim.log.levels.ERROR)
				return
			end
			state.opened_file = true
			picker:close()
		end, state.cwd)
	end

	local function keys(pane)
		local mappings = {
			["<CR>"] = { "confirm", mode = { "i", "n" }, desc = "Open file in working tree" },
			["o"] = { "confirm", mode = "n", desc = "Open file in working tree" },
			["f"] = { "git_annotate_filter", mode = "n", desc = "Filter commit history" },
			["<C-t>"] = { "git_annotate_toggle_tests", mode = { "i", "n" }, desc = "Toggle tests directory" },
			["<C-o>"] = {
				"git_annotate_toggle_diff",
				mode = { "i", "n" },
				desc = "Toggle files/input and diff preview",
			},
			["K"] = { "git_annotate_info", mode = "n", desc = "Show complete commit info" },
			["O"] = { "git_annotate_browse", mode = "n", desc = "Open pull request or commit" },
		}
		if pane ~= "preview" then
			mappings.n = { "git_annotate_older", mode = "n", desc = "Show older commit" }
			mappings.p = { "git_annotate_newer", mode = "n", desc = "Show newer commit" }
			mappings.P = { "git_annotate_newest", mode = "n", desc = "Show newest commit" }
			mappings.N = { "git_annotate_oldest", mode = "n", desc = "Show oldest commit" }
		end
		return mappings
	end

	return {
		title = state.working and "Working Tree Changes" or "Loading commit info…",
		cwd = state.cwd,
		focus = "list",
		format = "file",
		show_empty = true,
		transform = function(item)
			local path = "/" .. (item.file or ""):gsub("\\", "/") .. "/"
			return show_tests or not path:find("/tests/", 1, true)
		end,
		finder = function(opts, ctx)
			if state.working then
				return require("snacks.picker.source.git").status(opts, ctx)
			end
			return state.items or {}
		end,
		layout = function()
			local wide = vim.o.columns >= 100
			return {
				fullscreen = true,
				preview = true,
				layout = {
					box = wide and "horizontal" or "vertical",
					width = 0.9,
					height = 0.85,
					{
						box = "vertical",
						{
							box = "vertical",
							border = "rounded",
							title = "{title}",
							{ win = "input", height = 1, border = "bottom" },
							{ win = "list", border = "none" },
						},
						history:layout(wide and 0.45 or 0.5),
					},
					{
						win = "preview",
						title = "{preview}",
						border = "rounded",
						width = wide and 0.6 or nil,
						height = not wide and 0.6 or nil,
					},
				},
			}
		end,
		preview = function(ctx)
			preview_file_change(ctx, state)
		end,
		actions = {
			git_annotate_toggle_tests = function(picker)
				show_tests = not show_tests
				Snacks.notify((show_tests and "Disabled" or "Enabled") .. " **Tests Directory Filter**", {
					title = "Tests Directory Filter",
					level = show_tests and vim.log.levels.WARN or vim.log.levels.INFO,
				})
				picker.list:set_target()
				picker:find()
			end,
			git_annotate_filter = filter_commits,
			git_annotate_toggle_diff = toggle_diff_focus,
			git_annotate_older = function()
				history:move(1)
			end,
			git_annotate_newer = function()
				history:move(-1)
			end,
			git_annotate_newest = function()
				history:jump(false)
			end,
			git_annotate_oldest = function()
				history:jump(true)
			end,
			git_annotate_info = show_info,
			git_annotate_browse = function()
				open_commit_browser(state.working and "" or state.sha, main_win)
			end,
		},
		confirm = open_file,
		on_show = function(picker)
			active_picker = picker
			local revision = state.revision
			focus_picker_file(picker, source_file, state.cwd, nil, function()
				return state.revision == revision
			end)
			if state.loading then
				switch_commit(picker, { sha = state.sha, working = state.working, subject = state.subject }, true)
			else
				load_info(picker)
			end
			history.closed = false
			history:load()
		end,
		on_close = function()
			cancel_timer(switch_timer)
			cancel_preview(state)
			if state.renderer then
				require("git_annotate.preview").close(state.renderer)
			end
			state.revision = state.revision + 1
			history:close()
			if filter_float then
				filter_float:close()
			end
			if files_cancel then
				files_cancel()
				files_cancel = nil
			end
			info_request = info_request + 1
			if info_process then
				pcall(info_process.kill, info_process, 15)
				info_process = nil
			end
			if info_float then
				info_float:close()
				info_float = nil
			end
			vim.schedule(function()
				local target = state.opened_file and main_win or ann_win
				if
					vim.api.nvim_win_is_valid(target)
					and vim.api.nvim_win_get_tabpage(target) == vim.api.nvim_get_current_tabpage()
				then
					vim.api.nvim_set_current_win(target)
				end
			end)
		end,
		win = {
			input = { keys = keys("input") },
			list = { keys = keys("list") },
			preview = { keys = keys("preview") },
		},
	}
end

--- 打开 commit/working tree 文件列表与 diff preview
--- @param sha string
--- @param ann_win integer
--- @param main_win integer
--- @param cwd string
--- @param valid? fun(): boolean
--- @param path? string history pathspec
local function open_change_picker(sha, ann_win, main_win, cwd, valid, path)
	if not vim.api.nvim_win_is_valid(ann_win) or not vim.api.nvim_win_is_valid(main_win) then
		vim.notify("Git annotate: annotate or source window closed", vim.log.levels.WARN)
		return
	end

	local ok, snacks = pcall(require, "snacks")
	if not ok or not snacks.picker then
		vim.notify("Git annotate: d requires snacks.nvim", vim.log.levels.WARN)
		return
	end
	local source_buf = vim.api.nvim_win_get_buf(main_win)
	local source_file = vim.api.nvim_buf_get_name(source_buf)
	local working = is_uncommitted(sha)
	local state = { working = working, sha = not working and sha or nil, cwd = cwd, path = path }

	if working then
		vim.api.nvim_set_current_win(main_win)
		snacks.picker.pick(change_picker_opts(state, ann_win, main_win, source_file))
		return
	end

	load_commit_files(sha, cwd, function(items, root, err, truncated)
		if valid and not valid() then
			return
		end
		if not vim.api.nvim_win_is_valid(ann_win) or not vim.api.nvim_win_is_valid(main_win) then
			return
		end
		if vim.api.nvim_win_get_buf(main_win) ~= source_buf then
			return
		end
		if not items then
			vim.notify("Git annotate: " .. (err or "failed to load changed files"), vim.log.levels.ERROR)
			return
		end
		if truncated then
			vim.notify("Git annotate: changed file list truncated at 2 MiB", vim.log.levels.WARN)
		end

		state.root, state.items = root, items
		vim.api.nvim_set_current_win(main_win)
		local opts = change_picker_opts(state, ann_win, main_win, source_file)
		opts.items = items
		snacks.picker.pick(opts)
	end)
end

--- Open repository history at HEAD using the annotate diff picker.
--- Uses the current file's directory, or cwd for unnamed and special buffers.
--- With `scope = "cwd"`, uses cwd and only lists commits touching it.
--- @param opts? {scope?: "cwd"}
function M.log(opts)
	local ok, snacks = pcall(require, "snacks")
	if not ok or not snacks.picker then
		vim.notify("Git annotate: log requires snacks.nvim", vim.log.levels.WARN)
		return
	end
	local scoped = opts and opts.scope == "cwd"
	local win = vim.api.nvim_get_current_win()
	local buf = vim.api.nvim_get_current_buf()
	local filename = vim.api.nvim_buf_get_name(buf)
	local cwd = not scoped and vim.bo[buf].buftype == "" and filename ~= "" and vim.fn.fnamemodify(filename, ":h")
		or vim.fn.getcwd()
	log_request = log_request + 1
	local request = log_request
	local function valid()
		return request == log_request
			and vim.api.nvim_win_is_valid(win)
			and vim.api.nvim_get_current_win() == win
			and vim.api.nvim_win_get_buf(win) == buf
			and vim.api.nvim_buf_get_name(buf) == filename
	end

	vim.system(
		{ "git", "rev-parse", "--show-toplevel", "--show-prefix", "--verify", "HEAD" },
		{ cwd = cwd, text = true },
		vim.schedule_wrap(function(result)
			if not valid() then
				return
			end
			if result.code ~= 0 then
				vim.notify("Git annotate: " .. result.stderr, vim.log.levels.ERROR)
				return
			end
			local root, prefix, sha = result.stdout:match("^(.-)\n(.-)\n(%x+)\n?$")
			if not root or not sha then
				vim.notify("Git annotate: failed to resolve repository HEAD", vim.log.levels.ERROR)
				return
			end
			if not scoped or prefix == "" then
				open_change_picker(sha, win, win, root, valid)
				return
			end
			-- Start from the newest HEAD commit touching cwd; HEAD itself may not.
			local path = ":(top,literal)" .. prefix
			vim.system(
				{ "git", "log", "-1", "--format=%H", "HEAD", "--", path },
				{ cwd = root, text = true },
				vim.schedule_wrap(function(scoped_result)
					if not valid() then
						return
					end
					if scoped_result.code ~= 0 then
						vim.notify("Git annotate: " .. scoped_result.stderr, vim.log.levels.ERROR)
						return
					end
					local scoped_sha = scoped_result.stdout:match("^(%x+)")
					if not scoped_sha then
						vim.notify("Git annotate: no commits touch " .. prefix, vim.log.levels.WARN)
						return
					end
					open_change_picker(scoped_sha, win, win, root, valid, path)
				end)
			)
		end)
	)
end

--- 绑定侧边栏所有快捷键
--- @param ann_buf integer
--- @param ann_win integer
--- @param main_win integer
--- @param annotations table
--- @param cwd string
local function setup_keymaps(ann_buf, ann_win, main_win, annotations, cwd)
	-- 同步跳转两个窗口光标
	local function jump_to(lnum)
		lnum = math.max(1, math.min(#annotations, lnum))
		vim.api.nvim_win_set_cursor(ann_win, { lnum, 0 })
		vim.api.nvim_win_set_cursor(main_win, { lnum, 0 })
	end

	local function jump_to_hunk(lnum)
		jump_to(lnum)
		local hover = hover_requests[ann_buf]
		if hover and hover.key == "p" then
			hover.refresh(vim.api.nvim_win_get_cursor(ann_win))
		end
	end

	local function cur_sha()
		local lnum = vim.api.nvim_win_get_cursor(ann_win)[1]
		return annotations[lnum] and annotations[lnum].sha
	end

	-- q: 关闭侧边栏
	vim.keymap.set("n", "q", "<cmd>close<CR>", { noremap = true, silent = true, buffer = ann_buf })
	vim.keymap.set("n", "<Esc>", "<cmd>close<CR>", { noremap = true, silent = true, buffer = ann_buf })

	-- ]] / [[：跳转到当前 commit 在文件中的下一个/上一个块边界
	vim.keymap.set("n", "]]", function()
		local lnum = vim.api.nvim_win_get_cursor(ann_win)[1]
		local sha = annotations[lnum] and annotations[lnum].sha
		local i = lnum + 1
		while i <= #annotations and annotations[i].sha == sha do
			i = i + 1
		end
		while i <= #annotations and annotations[i].sha ~= sha do
			i = i + 1
		end
		if i <= #annotations then
			jump_to_hunk(i)
		end
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Next hunk of same commit" })

	vim.keymap.set("n", "[[", function()
		local lnum = vim.api.nvim_win_get_cursor(ann_win)[1]
		local sha = annotations[lnum] and annotations[lnum].sha
		local i = lnum - 1
		while i >= 1 and annotations[i].sha == sha do
			i = i - 1
		end
		while i >= 1 and annotations[i].sha ~= sha do
			i = i - 1
		end
		while i > 1 and annotations[i - 1].sha == sha do
			i = i - 1
		end
		if i >= 1 and annotations[i].sha == sha then
			jump_to_hunk(i)
		end
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Prev hunk of same commit" })

	-- 每个 commit 只保留在文件中首次出现的行，按行号顺序跳转。
	local commit_starts, seen = {}, {}
	for lnum, annotation in ipairs(annotations) do
		if not seen[annotation.sha] then
			seen[annotation.sha] = true
			commit_starts[#commit_starts + 1] = lnum
		end
	end

	-- ]c / [c：在各个 commit 首次出现的行之间跳转
	vim.keymap.set("n", "]c", function()
		local lnum = vim.api.nvim_win_get_cursor(ann_win)[1]
		for _, start in ipairs(commit_starts) do
			if start > lnum then
				jump_to(start)
				return
			end
		end
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Next unique commit start" })

	vim.keymap.set("n", "[c", function()
		local lnum = vim.api.nvim_win_get_cursor(ann_win)[1]
		for i = #commit_starts, 1, -1 do
			if commit_starts[i] < lnum then
				jump_to(commit_starts[i])
				return
			end
		end
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Prev unique commit start" })

	-- K: 浮动窗口展示简要 commit 信息
	vim.keymap.set("n", "K", function()
		show_sidebar_float("K", ann_win, ann_buf, function(done)
			return load_commit_info(cur_sha(), cwd, done)
		end)
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Show commit info (float)" })

	vim.keymap.set("n", "p", function()
		local ok, diff = pcall(require, "snacks.picker.util.diff")
		if not ok then
			vim.notify("Git annotate: p requires snacks.nvim", vim.log.levels.WARN)
			return
		end
		local annotation = annotations[vim.api.nvim_win_get_cursor(ann_win)[1]]
		show_sidebar_float("p", ann_win, ann_buf, function(done, row)
			return load_hunk(annotations[row], cwd, done)
		end, function(buf, lines)
			diff.render(buf, vim.api.nvim_create_namespace("GitAnnotateHunk"), lines, {})
		end, annotation_title(annotation))
	end, { silent = true, buffer = ann_buf, desc = "Preview annotated hunk" })

	vim.keymap.set("n", "f", function()
		local ok, snacks = pcall(require, "snacks")
		if not ok or not snacks.picker then
			vim.notify("Git annotate: f requires snacks.nvim", vim.log.levels.WARN)
			return
		end
		local annotation = annotations[vim.api.nvim_win_get_cursor(ann_win)[1]]
		local command = annotated_diff_command(annotation)
		local source_buf = vim.api.nvim_win_get_buf(main_win)
		local keys = {
			["<CR>"] = { "confirm", mode = { "n", "i" }, desc = "Jump to change" },
			o = { "confirm", mode = "n", desc = "Jump to change" },
		}
		snacks.picker.pick({
			title = annotation_title(annotation),
			cwd = cwd,
			finder = "diff",
			cmd = command[1],
			args = vim.list_slice(command, 2),
			format = "git_status",
			preview = "diff",
			focus = "list",
			main = { file = false },
			win = { input = { keys = keys }, list = { keys = keys }, preview = { keys = keys } },
			confirm = function(picker, item, action)
				jump_to_file_hunk(picker, item, action, annotation, cwd, main_win, source_buf)
			end,
			on_show = function(picker)
				local function select_hunk()
					if picker.closed then
						return
					end
					local index = 1
					for item, i in picker:iter() do
						if item.pos[1] > annotation.orig_line then
							break
						end
						index = i
					end
					picker.list:view(index)
				end
				if picker.matcher.task:running() then
					picker.matcher.task:on("done", vim.schedule_wrap(select_hunk))
				else
					select_hunk()
				end
			end,
		})
	end, { silent = true, buffer = ann_buf, desc = "Show all hunks for this file and commit" })

	vim.keymap.set("n", "O", function()
		open_commit_browser(cur_sha(), main_win)
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Open pull request or commit" })

	-- d: 用 Snacks picker 展示变更文件列表与 diff
	vim.keymap.set("n", "d", function()
		open_change_picker(cur_sha(), ann_win, main_win, cwd)
	end, { noremap = true, silent = true, buffer = ann_buf, desc = "Show commit diff (picker)" })
end

--- 创建侧边栏并设置所有交互逻辑（从异步回调中调用）
--- @param annotations {text: string, author_time: integer, sha: string, uncommitted: boolean}[]
--- @param bufnr integer 主 buffer
--- @param main_win integer 主窗口
--- @param top integer 主窗口顶部行号
--- @param current_line integer 主窗口光标行号
--- @param cwd string 仓库根目录
function M._open_sidebar(annotations, bufnr, main_win, top, current_line, cwd)
	-- 在左侧创建侧边栏
	vim.cmd.vsplit({ mods = { keepalt = true, split = "aboveleft" } })
	local ann_win = vim.api.nvim_get_current_win()
	local ann_buf = vim.api.nvim_create_buf(false, true)
	vim.api.nvim_win_set_buf(ann_win, ann_buf)

	-- 填充内容
	local lines = vim.tbl_map(function(a)
		return a.text
	end, annotations)
	vim.api.nvim_buf_set_lines(ann_buf, 0, -1, false, lines)

	-- 自动宽度：取最长行宽，+1 留右边距
	local max_width = 0
	for _, l in ipairs(lines) do
		max_width = math.max(max_width, vim.fn.strdisplaywidth(l))
	end
	vim.api.nvim_win_set_width(ann_win, max_width + 1)

	define_highlights()
	apply_highlights(annotations, ann_buf)

	-- buffer 属性
	local bo = vim.bo[ann_buf]
	bo.buftype = "nofile"
	bo.bufhidden = "wipe"
	bo.modifiable = false
	bo.filetype = "gitannotate"

	-- 窗口属性
	local wlo = vim.wo[ann_win][0]
	local original_options = {}
	for _, name in ipairs({
		"number",
		"relativenumber",
		"signcolumn",
		"foldcolumn",
		"foldenable",
		"wrap",
		"list",
		"spell",
		"statuscolumn",
		"winfixwidth",
		"scrollbind",
	}) do
		original_options[name] = wlo[name]
	end
	wlo.number = false
	wlo.relativenumber = false
	wlo.signcolumn = "no"
	wlo.foldcolumn = "0"
	wlo.foldenable = false
	wlo.wrap = false
	wlo.list = false
	wlo.spell = false
	wlo.statuscolumn = ""
	wlo.winfixwidth = true
	wlo.scrollbind = true

	-- 对齐滚动位置
	vim.cmd(tostring(top))
	vim.cmd("normal! zt")
	vim.cmd(tostring(current_line))
	vim.cmd("normal! 0")

	-- 主窗口也开启 scrollbind
	local main_wlo = vim.wo[main_win][0]
	local orig_scrollbind = main_wlo.scrollbind
	local orig_wrap = main_wlo.wrap
	local orig_foldenable = main_wlo.foldenable
	main_wlo.scrollbind = true
	main_wlo.wrap = false
	main_wlo.foldenable = false

	vim.cmd.redraw()
	vim.cmd.syncbind()

	setup_keymaps(ann_buf, ann_win, main_win, annotations, cwd)

	local group = vim.api.nvim_create_augroup("GitAnnotateSync" .. ann_win, { clear = true })
	vim.api.nvim_create_autocmd("ColorScheme", { group = group, callback = define_highlights })
	vim.api.nvim_create_autocmd("OptionSet", {
		group = group,
		pattern = "background",
		callback = define_highlights,
	})
	local cleaned = false
	local function cleanup()
		if cleaned then
			return
		end
		cleaned = true
		vim.api.nvim_del_augroup_by_id(group)
		if hover_requests[ann_buf] then
			hover_requests[ann_buf].close()
		end
		if vim.api.nvim_win_is_valid(main_win) then
			main_wlo.scrollbind = orig_scrollbind
			main_wlo.wrap = orig_wrap
			main_wlo.foldenable = orig_foldenable
		end
	end
	local function close_sidebar()
		cleanup()
		if vim.api.nvim_win_is_valid(ann_win) then
			local normal_windows = 0
			for _, win in ipairs(vim.api.nvim_list_wins()) do
				if vim.api.nvim_win_get_config(win).relative == "" then
					normal_windows = normal_windows + 1
				end
			end
			if normal_windows == 1 then
				-- Neovim must retain one normal window after the source closes.
				vim.api.nvim_win_set_buf(ann_win, vim.api.nvim_create_buf(true, false))
				for name, value in pairs(original_options) do
					wlo[name] = value
				end
			else
				vim.api.nvim_win_close(ann_win, true)
			end
		end
	end

	local previous_win
	vim.api.nvim_create_autocmd({ "WinLeave", "WinEnter" }, {
		group = group,
		callback = function(event)
			local target = vim.api.nvim_get_current_win()
			if event.event == "WinLeave" then
				previous_win = target
				return
			end
			local source = target == main_win and ann_win or target == ann_win and main_win or nil
			if not source or source ~= previous_win then
				return
			end
			if
				cleaned
				or not vim.api.nvim_win_is_valid(source)
				or vim.api.nvim_win_get_buf(main_win) ~= bufnr
				or vim.api.nvim_win_get_buf(ann_win) ~= ann_buf
			then
				return
			end
			local cursor = vim.api.nvim_win_get_cursor(target)
			cursor[1] = math.min(
				vim.api.nvim_win_get_cursor(source)[1],
				vim.api.nvim_buf_line_count(vim.api.nvim_win_get_buf(target))
			)
			vim.api.nvim_win_set_cursor(target, cursor)
		end,
	})

	vim.api.nvim_create_autocmd({ "BufEnter", "BufWinEnter" }, {
		group = group,
		callback = function()
			if vim.api.nvim_win_is_valid(main_win) and vim.api.nvim_win_get_buf(main_win) ~= bufnr then
				close_sidebar()
			end
		end,
	})
	vim.api.nvim_create_autocmd("WinClosed", {
		pattern = tostring(main_win),
		group = group,
		callback = function()
			cleanup()
			-- Wait until the source has actually been removed before counting windows.
			vim.schedule(close_sidebar)
		end,
	})
	vim.api.nvim_create_autocmd("WinClosed", {
		pattern = tostring(ann_win),
		group = group,
		callback = cleanup,
	})

	-- 打开后默认聚焦侧边栏，便于直接使用 annotate 快捷键
	vim.api.nvim_set_current_win(ann_win)
end

--- 打开/关闭 Git annotate 侧边栏
function M.annotate()
	-- A second toggle cancels loading, including callbacks already queued.
	if pending_request then
		local request = pending_request
		pending_request = nil
		if request.process then
			pcall(request.process.kill, request.process, 15)
		end
		return
	end
	for _, w in ipairs(vim.api.nvim_list_wins()) do
		local b = vim.api.nvim_win_get_buf(w)
		if vim.bo[b].filetype == "gitannotate" then
			vim.api.nvim_win_close(w, true)
			return
		end
	end

	local bufnr = vim.api.nvim_get_current_buf()
	local filename = vim.api.nvim_buf_get_name(bufnr)
	if filename == "" then
		vim.notify("Git annotate: No file associated with current buffer", vim.log.levels.WARN)
		return
	end
	local main_win = vim.api.nvim_get_current_win()
	local changedtick = vim.api.nvim_buf_get_changedtick(bufnr)
	local request = {}
	pending_request = request
	local function request_is_valid()
		return pending_request == request
			and vim.api.nvim_win_is_valid(main_win)
			and vim.api.nvim_buf_is_valid(bufnr)
			and vim.api.nvim_win_get_buf(main_win) == bufnr
			and vim.api.nvim_buf_get_name(bufnr) == filename
			and vim.api.nvim_buf_get_changedtick(bufnr) == changedtick
			and vim.api.nvim_get_current_win() == main_win
	end
	local function finish()
		if pending_request == request then
			pending_request = nil
		end
	end

	vim.notify("Git annotate: loading…", vim.log.levels.INFO)
	request.process = vim.system(
		{ "git", "rev-parse", "--show-toplevel" },
		{
			text = true,
			cwd = vim.fn.fnamemodify(filename, ":h"),
		},
		vim.schedule_wrap(function(root_result)
			if not request_is_valid() then
				finish()
				return
			end
			if root_result.code ~= 0 then
				finish()
				vim.notify(
					"Git annotate: " .. (root_result.stderr or "failed to find repository"),
					vim.log.levels.ERROR
				)
				return
			end
			local cwd = root_result.stdout:gsub("\n$", "")
			request.process = vim.system(
				{ "git", "blame", "--line-porcelain", "--", filename },
				{
					text = true,
					cwd = cwd,
				},
				vim.schedule_wrap(function(result)
					if not request_is_valid() then
						finish()
						return
					end
					finish()
					if result.code ~= 0 then
						vim.notify("Git annotate: git blame failed\n" .. (result.stderr or ""), vim.log.levels.ERROR)
						return
					end
					local annotations = parse_blame(vim.split(result.stdout, "\n", { plain = true }))
					if #annotations == 0 then
						vim.notify("Git annotate: no blame data", vim.log.levels.WARN)
						return
					end
					local top = vim.fn.line("w0") + vim.wo.scrolloff
					local current_line = math.min(vim.fn.line("."), #annotations)
					M._open_sidebar(annotations, bufnr, main_win, top, current_line, cwd)
				end)
			)
		end)
	)
end

return M
