import { Check, ChevronUp, CircleAlert, CircleHelp, LoaderCircle } from 'lucide-react'
import { useState } from 'react'
import './ToolActivity.css'

const labels = new Map(Object.entries({
  get_current_datetime: '查询时间', get_weather: '查询天气', get_api_usage: '查询 API 额度',
  get_system_hardware_status: '查看硬件状态', set_reminder: '设置提醒',
  fetch_all_live2d_models: '查看服装', change_character_live2d: '换装', start_lottery: '抽签',
  web_search: '搜索网页', read_url: '阅读网页', deepseek_web_search: '搜索网页',
  deepseek_read_url: '阅读网页', deepseek_citations: '整理引用',
  grep_search_in_file: '检索文件', list_directory: '浏览目录', read_file_content: '读取文件',
  export_document: '导出文档', list_theater_scripts: '查询小剧场',
  create_theater_script: '新建小剧场', continue_theater_script: '续写小剧场',
}))

// 只合并相邻同名调用。并行返回时仍保留开始顺序和每组失败数。
function groupCalls(calls) {
  const groups = []
  for (const call of calls) {
    let group = groups[groups.length - 1]
    if (!group || group.name !== call.tool_name) {
      group = { id: call.tool_call_id, name: call.tool_name, total: 0, running: 0, failed: 0, interrupted: 0 }
      groups.push(group)
    }
    group.total++
    if (['running', 'interrupted', 'failed'].includes(call.status)) group[call.status]++
  }
  return groups
}

function ToolRow({ group }) {
  const { name, total, running, failed, interrupted } = group
  const status = running ? 'running' : failed ? 'failed' : interrupted ? 'interrupted' : 'completed'
  const Icon = { running: LoaderCircle, completed: Check, failed: CircleAlert, interrupted: CircleHelp }[status]
  const label = labels.get(name) || '调用工具'
  return (
    <li className={`tool-row is-${status}`}>
      <Icon size={16} aria-hidden="true" />
      <span>{running ? '正在' : ''}{label}{total > 1 && ` × ${total}`}</span>
      {failed > 0 && <small>{total > 1 && `${failed} 次`}失败</small>}
      {interrupted > 0 && <small>{total > 1 && `${interrupted} 次`}未确认</small>}
      {status === 'completed' && <small>已完成</small>}
    </li>
  )
}

function Thinking() {
  return <span className="tool-thinking">正在思考<i aria-hidden="true" /></span>
}

export function ToolActivity({ calls, compact = false }) {
  const [expanded, setExpanded] = useState(false)
  if (!calls?.length) return null
  const groups = groupCalls(calls)
  const active = groups.filter(group => group.running)
  const current = active[active.length - 1]
  const rows = (
    <ul className="tool-rows" aria-label="本轮工具进度">
      {groups.map(group => <ToolRow key={group.id} group={group} />)}
    </ul>
  )

  if (!compact) {
    return (
      <div className="tool-card">
        {rows}
        {!current && <Thinking />}
      </div>
    )
  }

  return (
    <div className="tool-float">
      {expanded && <div className="tool-card">{rows}</div>}
      <button type="button" className="tool-pill" aria-expanded={expanded}
        onClick={() => setExpanded(value => !value)}>
        <span role="status" key={current?.id || 'thinking'}>
          {current ? <>
            <LoaderCircle size={16} aria-hidden="true" />
            正在{labels.get(current.name) || '调用工具'}
            {current.total > 1 && ` × ${current.total}`}
          </> : <Thinking />}
        </span>
        {groups.some(g => g.failed || g.interrupted) && <CircleAlert size={15} aria-label="有失败或未确认的操作" />}
        <ChevronUp size={16} aria-hidden="true" />
      </button>
    </div>
  )
}
