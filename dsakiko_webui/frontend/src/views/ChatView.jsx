import { List, UserRound } from 'lucide-react'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { AvatarMenu } from '../components/AvatarMenu'
import { AvatarPickerSheet } from '../components/AvatarPickerSheet'
import { IconButton } from '../components/IconButton'
import { LanguageSwitcher } from '../components/LanguageSwitcher'
import { MessageComposer } from '../components/MessageComposer'
import { PlaybackButton } from '../components/PlaybackButton'
import { ToolActivity } from '../components/ToolActivity'

function visibleText(message, displayLanguage) {
  if (displayLanguage === 'translation' && message.translation) return message.translation
  return message.text
}

export function ChatView({ state, actions, audio }) {
  const listRef = useRef(null)
  const nearBottom = useRef(true)
  const hasTranslation = useMemo(
    () => state.messages.some((message) => message.role === 'assistant' && message.translation),
    [state.messages],
  )
  const draft = state.draftsByChatId[state.currentChatId] || ''
  const pendingImages = state.pendingImagesByChatId[state.currentChatId] || []
  const busy = state.phase !== 'idle'
  const [typingTurnId, setTypingTurnId] = useState(null)
  const [avatarCharacterId, setAvatarCharacterId] = useState(null)

  useEffect(() => {
    if (!busy || !state.turnId) return undefined
    const timer = window.setTimeout(
      () => setTypingTurnId(state.turnId),
      1_000 + Math.random() * 4_000,
    )
    return () => window.clearTimeout(timer)
  }, [busy, state.turnId])

  const showTypingStatus = busy && typingTurnId === state.turnId

  // Position a newly opened/switched chat at the end before the first paint.
  useLayoutEffect(() => {
    const list = listRef.current
    if (!list) return
    list.scrollTop = list.scrollHeight
    nearBottom.current = true
  }, [state.currentChatId])

  useEffect(() => {
    const list = listRef.current
    if (!list) return
    list.scrollTo({ top: list.scrollHeight, behavior: 'smooth' })
  }, [state.messages, state.phase])

  // 工具状态比消息更新得更频繁，仅在用户停留于底部时跟随卡片增高。
  useLayoutEffect(() => {
    const list = listRef.current
    if (list && nearBottom.current && state.toolCalls?.length) list.scrollTop = list.scrollHeight
  }, [state.toolCalls])

  return (
    <section
      className="screen chat-screen"
      style={{ '--character-accent': state.character?.accent || '#c83f5c' }}
      aria-label={`${state.character?.name || ''}的消息`}
    >
      <header className="top-bar chat-header">
        <IconButton label="打开对话列表" onClick={actions.openChatList}>
          <List size={24} />
        </IconButton>
        <div className="chat-header__identity">
          <strong>{state.character?.name || '加载中'}</strong>
          <span className="online-state">
            <i />{showTypingStatus && !state.toolCalls?.length ? '对方正在输入...' : '在线'}
          </span>
        </div>
        <div className="chat-header__actions">
          <LanguageSwitcher
            value={state.displayLanguage}
            disabled={!hasTranslation}
            onChange={actions.setDisplayLanguage}
          />
          <IconButton label="切换到角色模式" onClick={() => actions.setView('character')}>
            <UserRound size={22} />
          </IconButton>
        </div>
      </header>

      <div ref={listRef} className="message-list" aria-live="polite"
        onScroll={({ currentTarget: list }) => {
          nearBottom.current = list.scrollHeight - list.clientHeight - list.scrollTop < 48
        }}>
        {state.messages.length > 0 && <p className="message-time">最近消息</p>}
        {state.messages.map((message) => {
          const isPlaying = (
            message.id === audio.playback.messageId
            && audio.playback.status === 'playing'
          )
          return (
            <div
              key={message.id}
              className={`message-row message-row--${message.role} ${isPlaying ? 'is-playing' : ''}`}
              data-emotion={message.emotion || undefined}
            >
              {message.role === 'assistant' && (
                <AvatarMenu character={state.character} onChange={() => setAvatarCharacterId(state.character.id)} />
              )}
              <div className="message-bubble">
                {message.attachments?.length > 0 && (
                  <div className="message-images">
                    {message.attachments.map((attachment, index) => (
                      attachment.image_url && (
                        <img
                          key={`${message.id}-image-${index}`}
                          src={attachment.image_url}
                          alt={attachment.original_name || '消息图片'}
                        />
                      )
                    ))}
                  </div>
                )}
                {visibleText(message, state.displayLanguage) && (
                  <p>{visibleText(message, state.displayLanguage)}</p>
                )}
                {message.role === 'assistant' && message.audio_url && (
                  <div className="message-audio-row">
                    <PlaybackButton
                      message={message}
                      playback={audio.playback}
                      onToggle={audio.toggleMessage}
                    />
                  </div>
                )}
              </div>
            </div>
          )
        })}
        {busy && <ToolActivity key={state.turnId} calls={state.toolCalls} />}
      </div>

      <MessageComposer
        value={draft}
        busy={busy}
        characterName={state.character?.name}
        onChange={(value) => actions.updateDraft(state.currentChatId, value)}
        attachments={pendingImages}
        imageInputSupported={Boolean(state.capabilities.image_input)}
        onAddImages={actions.addImages}
        onRemoveAttachment={actions.removePendingImage}
        onSend={actions.sendMessage}
        onCancel={actions.cancelTurn}
      />
      {avatarCharacterId && avatarCharacterId === state.character?.id && (
        <AvatarPickerSheet key={avatarCharacterId} character={state.character}
          onClose={() => setAvatarCharacterId(null)} onLoad={actions.loadSettings} onSave={actions.saveSettings} />
      )}
    </section>
  )
}
