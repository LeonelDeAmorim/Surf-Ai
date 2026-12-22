
import time
import pydirectinput

time.sleep(3)

print("Holding A")
pydirectinput.keyDown("a")

time.sleep(0.5)
pydirectinput.keyUp("a")

print("Holding D")
pydirectinput.keyDown("d")
time.sleep(0.5)
pydirectinput.keyUp("d")