// Which component draws which card, and which placeholder to show while a tool is still running.
// Adding a card: a component here, a payload builder in mcp_server/views.py, and the tool returning card_result().
import { ListCard } from './ListCard';
import { NoteCard } from './NoteCard';

export const CARDS = { note: NoteCard, list: ListCard };

export const PLACEHOLDER_FOR = {
  get_note: 'note', create_note: 'note', append_to_note: 'note', replace_in_note: 'note', update_note: 'note',
  search_notes: 'list', list_notes: 'list', find_note: 'list', get_notes: 'list',
};
