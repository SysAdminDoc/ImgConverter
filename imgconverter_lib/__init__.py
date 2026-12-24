"""Parts of ImgConverter that work on their own, without Qt or the main module.

Each module takes the paths and callbacks it needs as arguments, so the app
looks them up when it calls, and tests can point them somewhere else.
"""
