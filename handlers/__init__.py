"""Handler registration.

Order matters: commands first, then the private-chat assistant, then the group
catch-all, then the error handler.
"""

from telegram.ext import Application

from handlers.agent_chat import register as register_agent
from handlers.announce import register as register_announce
from handlers.ask import register as register_ask
from handlers.chat import register as register_chat
from handlers.errors import register as register_errors
from handlers.files import register as register_files
from handlers.misc import register as register_misc
from handlers.quick import register as register_quick
from handlers.search import register as register_search
from handlers.start import register as register_start
from handlers.summary import register as register_summary


def register_all(application: Application) -> None:
    register_start(application)
    register_misc(application)
    register_ask(application)
    register_announce(application)
    register_summary(application)
    register_search(application)
    register_quick(application)
    register_files(application)  # uploads, before the text handlers
    register_agent(application)  # private chats
    register_chat(application)  # group catch-all, must come last
    register_errors(application)
