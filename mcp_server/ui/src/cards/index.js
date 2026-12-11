// Which component draws which card, and which placeholder to show while a tool is still running.
// Adding a card: a component here, a payload builder in mcp_server/views.py, and the tool returning card_result().
import { AgendaCard } from './AgendaCard';
import { ListCard } from './ListCard';
import { NoteCard } from './NoteCard';
import { TasksCard } from './TasksCard';

export const CARDS = { note: NoteCard, list: ListCard, tasks: TasksCard, agenda: AgendaCard };

export const PLACEHOLDER_FOR = {
  get_note: 'note', create_note: 'note', append_to_note: 'note', replace_in_note: 'note', update_note: 'note',
  search_notes: 'list', list_notes: 'list', find_note: 'list', get_notes: 'list', list_tasks: 'list',
  agenda: 'agenda', list_reminders: 'agenda', set_reminder: 'agenda',
};
