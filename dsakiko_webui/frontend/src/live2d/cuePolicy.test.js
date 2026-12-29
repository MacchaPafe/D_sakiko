import { describe, expect, it } from 'vitest'
import {
  live2dCueFromState,
  motionCandidatesForCue,
  selectMotion,
  selectSemanticExpression,
  planFollowUp,
  followMotionTime,
} from './cuePolicy'

describe('Live2D cue policy', () => {
  it('binds the clock to one playback instance and ignores cues on text-only lines', () => {
    const playingMessage = { id: 'm', speech_cue: { latest: 8, pauses: [[5, 5.4]] } }
    const readPosition = (id, instance) => id === 'm' && instance === 4 ? 5.4 : null
    const play = (status, instanceId) => live2dCueFromState({
      playingMessage, playback: { status, instanceId }, readPosition,
    })
    expect(play('playing', 4).position()).toBe(5.4)
    expect(play('playing', 3).position()).toBeNull()
    expect(play('presenting', 4).speech).toBeUndefined()
  })

  it('requires both a quiet gap after the opening and time to hold the pose', () => {
    expect(followMotionTime([[3, 5], [4, 4.4], [5, 5.4]], 3)).toBe(5.4)
    expect(followMotionTime([[4, 5.5]], 4)).toBeNull()
  })

  it('does not repeat the only V2 motion, even with duplicate paths', () => {
    const cue = { kind: 'speaking', position: () => 0, speech: { pauses: [[4, 5]] } }
    for (const files of [['a.mtn'], ['a.mtn', './A.mtn']]) {
      const capabilities = { motion_files_by_group: { happy: files } }
      expect(planFollowUp({ version: 'v2', capabilities }, cue, { group: 'happy', index: 0 })).toBeNull()
    }
  })

  it('uses the approved speaking fallback chain', () => {
    expect(motionCandidatesForCue({ kind: 'speaking', emotion: 'sadness' })).toEqual([
      'sadness',
      'talking_motion',
      'idle_motion',
      'IDLE',
    ])
  })

  it('falls back to talking motion and keeps its motion expression', () => {
    const capabilities = {
      motion_files_by_group: {
        talking_motion: ['nod.motion3.json'],
      },
      expressions_by_motion: {
        talking_motion: ['exp_serious01'],
      },
    }

    expect(selectMotion(
      capabilities,
      { kind: 'speaking', emotion: 'fear' },
      () => 0,
    )).toEqual({
      group: 'talking_motion',
      index: 0,
      expression: 'exp_serious01',
    })
  })

  it('falls back from cue expression to idle expression', () => {
    const capabilities = {
      semantic_expressions: {
        idle: ['exp_idle01'],
      },
    }
    expect(selectSemanticExpression(capabilities, {
      kind: 'speaking',
      emotion: 'fear',
    })).toBe('exp_idle01')
  })

  it('enters speaking only after actual audio playback starts', () => {
    const cue = live2dCueFromState({
      phase: 'tts',
      turnId: 'turn_one',
      currentChatId: 'chat_one',
      playback: {
        status: 'playing',
        instanceId: 2,
        messageId: 'message_one',
        duration: 8.4,
      },
      playingMessage: { id: 'message_one', emotion: 'sadness' },
      cancelledTurnId: null,
    })
    expect(cue).toEqual({
      kind: 'speaking',
      key: 'speaking:message_one:2',
      emotion: 'sadness',
      duration: 8.4,
      performance: null,
      turnId: 'turn_one',
      silent: false,
    })
  })

  it('keeps thinking while audio is only loading', () => {
    const cue = live2dCueFromState({
      phase: 'tts',
      turnId: 'turn_one',
      currentChatId: 'chat_one',
      playback: { status: 'loading', instanceId: 0, messageId: 'message_one' },
      playingMessage: { id: 'message_one', emotion: 'sadness' },
      cancelledTurnId: null,
    })
    expect(cue.kind).toBe('thinking')
  })

  it('returns to idle on pause even while the backend remains busy', () => {
    const cue = live2dCueFromState({
      phase: 'tts',
      turnId: 'turn_one',
      currentChatId: 'chat_one',
      playback: { status: 'paused', instanceId: 2, messageId: 'message_one' },
      playingMessage: { id: 'message_one', emotion: 'sadness' },
      cancelledTurnId: null,
    })
    expect(cue.kind).toBe('idle')
  })

  it('lets cancellation preempt thinking immediately', () => {
    const cue = live2dCueFromState({
      phase: 'thinking',
      turnId: 'turn_one',
      currentChatId: 'chat_one',
      playback: { status: 'idle', instanceId: 0, messageId: null },
      playingMessage: null,
      cancelledTurnId: 'turn_one',
    })
    expect(cue).toEqual({ kind: 'idle', key: 'cancelled:turn_one' })
  })
})
