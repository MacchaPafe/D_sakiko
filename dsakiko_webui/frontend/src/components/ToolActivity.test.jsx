import { afterEach, expect, it } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { conversationReducer, initialConversationState } from '../state/conversationReducer'
import { ToolActivity } from './ToolActivity'

afterEach(cleanup)

const call = (id, status, name = 'read_url') => ({ tool_call_id: id, tool_name: name, status })
const calls = [call('a', 'completed', 'web_search'), call('b', 'failed'), call('c', 'running')]

it('groups adjacent calls and shows partial failures while another call runs', () => {
  const view = render(<ToolActivity calls={calls} />)
  expect(screen.getAllByRole('listitem')).toHaveLength(2)
  expect(screen.getByText('正在阅读网页 × 2')).toBeTruthy()
  expect(screen.getByText('1 次失败')).toBeTruthy()
  expect(screen.queryByText('正在思考')).toBeNull()
  view.rerender(<ToolActivity calls={[...calls.slice(0, 2), call('c', 'completed')]} />)
  expect(screen.getByText('正在思考')).toBeTruthy()
  expect(screen.getByText('1 次失败')).toBeTruthy()
})

it('opens the current turn only in the character pill', () => {
  const view = render(<ToolActivity calls={calls} compact />)
  expect(screen.queryByRole('list')).toBeNull()
  fireEvent.click(screen.getByRole('button'))
  expect(screen.getByText('搜索网页')).toBeTruthy()
  fireEvent.click(screen.getByRole('button'))
  expect(screen.queryByRole('list')).toBeNull()
  view.rerender(<ToolActivity calls={[]} compact />)
  expect(screen.queryByRole('button')).toBeNull()
})

it('restores progress without replaying stale events and clears it on completion or error', () => {
  const send = (state, type, data, turn = 't') => conversationReducer(state, {
    type: 'runtime_event', event: { type, chat_id: 'c', turn_id: turn, data },
  })
  let state = send(initialConversationState, 'state_snapshot', {
    current_chat_id: 'c', turn_id: 't', phase: 'thinking', messages: [], tool_calls: calls,
  })
  expect(send(state, 'tool_call_started', call('b', 'running'))).toBe(state)
  expect(send(state, 'tool_call_updated', call('c', 'completed'), 'other')).toBe(state)
  state = send(state, 'tool_call_updated', call('c', 'completed'))
  state = send(state, 'assistant_turn_phase', { phase: 'tts' })
  expect(state.toolCalls.map(item => item.status)).toEqual(['completed', 'failed', 'completed'])
  expect(send(state, 'error', {}).toolCalls).toEqual([])
  state = send(state, 'assistant_turn_complete', { status: 'cancelled' })
  expect(state.toolCalls).toEqual([])
  expect(send(state, 'tool_call_started', calls[2])).toBe(state)
})
