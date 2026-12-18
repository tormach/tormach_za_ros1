from ..rpl import Command


class ListUserFrames(Command):
    name = 'list_user_frames'

    def __init__(self):
        super().__init__()

    def execute(self):
        print(f'executing {self.name}')
        return []

    def __str__(self):
        return self.name
